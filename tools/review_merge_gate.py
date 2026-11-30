"""Latest-identity aggregate gate: pure decision plus Check publication.

No provider call, source fetch, target execution or merge. A success is one
necessary condition for a human merge decision, never an approval. Receipts and
CI rows are untrusted until bound to the expected App and the current revision.
Design: docs/global-review-design.ja.md section 5.
"""
from __future__ import annotations

import base64
from datetime import timedelta

from _central_review_hub_engine import checks, create_check
from _central_review_hub_support import (
    LANES, RECEIPT, object_api, positive, quote, require, sha, stamp, strict_json, utc,
)
from review_contracts import (
    ACTIONS_APP, CHECK_STATES, DIGEST, GATE, SHA, canonical, digest, job_identity, lane_engines,
    pinned_to_base, policy_digest,
)
from review_providers import REVIEWERS, declared_builders, model_matches

RUNNING_SECONDS = 1800  # Job timeout plus margin; an older open receipt is unknown.
MARKER = "```json\n"
FENCE_END = "\n```"
# Highest first: one closed/error/stale fact outranks any passing evidence.
PRECEDENCE = ("closed", "error", "stale", "running", "pending", "manual_required", "findings")


def parse_receipt(row):
    """Strict projection of a central receipt; None for any malformed summary."""
    try:
        text = row["output"]["summary"]
        require(type(text) is str and len(text.encode()) <= 48000
                and text.count(MARKER) == 1 and text.endswith(FENCE_END))
        report = strict_json(text.split(MARKER, 1)[1][:-len(FENCE_END)])
        require(type(report) is dict and report.get("merge_authorized") is False
                and type(report.get("lanes")) is dict)
        return report
    except Exception:
        return None


def review_facts(rows, *, app_id, base, head, now):
    """(states, report) from the receipt Checks of exactly this base/head."""
    identity = base + ":" + head
    foreign = [r for r in rows if (r.get("app") or {}).get("id") != app_id]
    ours = [r for r in rows if r not in foreign]
    matching = [r for r in ours if r.get("external_id") == identity]
    if foreign:
        # Same-name evidence from another integration is never ignored or merged.
        return {("manual_required", "receipt_source_conflict")}, None
    if not matching:
        return ({("stale", "receipt_for_other_base")} if ours
                else {("pending", "review_not_recorded")}), None
    if len(matching) != 1:
        return {("error", "duplicate_receipts")}, None
    row = matching[0]
    if row.get("status") != "completed":
        try:
            fresh = now - utc(row.get("started_at")) <= timedelta(seconds=RUNNING_SECONDS)
        except Exception:
            fresh = False
        return {("running", "review_running") if fresh
                else ("error", "review_outcome_unknown")}, None
    report = parse_receipt(row)
    if report is None:
        return {("error", "receipt_malformed")}, None
    status = report.get("status")
    if report.get("base_tip_sha") != base or report.get("head_sha") != head:
        return {("error", "receipt_binding_mismatch")}, None
    if status == "STALE_OR_UNVERIFIABLE":
        return {("stale", "review_became_stale")}, None
    if status == "SOURCE_BLOCKED_OR_UNKNOWN":
        return {("manual_required", "source_unsupported_or_oversized")}, None
    if status != "BOTH_RECORDED_NOT_ACCEPTED":
        return {("error", "review_incomplete")}, None
    states = set()
    for lane in LANES:
        record = report["lanes"].get(lane)
        if (type(record) is not dict or record.get("status") != "completed"
                or any(record.get(k) != report.get(k) for k in
                       ("base_tip_sha", "base_sha", "head_sha", "diff_sha256"))):
            return {("error", "lane_receipt_invalid")}, None
        counts = [record.get(k) for k in ("finding_count", "gap_count")]
        if any(type(n) is not int or n < 0 for n in counts):
            return {("error", "lane_receipt_invalid")}, None
        if counts[0]:
            states.add(("findings", "findings_unresolved"))
        if counts[1]:
            states.add(("manual_required", "validation_gaps_unresolved"))
    # The producer's own verdict must agree with its body; a failed Check proves nothing.
    if row.get("conclusion") != ("action_required" if states else "success"):
        return {("error", "receipt_conclusion_mismatch")}, None
    return states, report


def independence_facts(report, rule, builders):
    """Builder-relative independence; an undeclared builder never satisfies it.

    Builders come from human-applied 'builder:<provider>@<head>' labels. They are a trusted
    declaration, not proof; each named provider is removed from the independent count.
    """
    for lane in LANES:
        record = report["lanes"][lane]
        if (record.get("reviewer_provider") != REVIEWERS[lane]["provider"]
                or not model_matches(lane, record.get("reviewer_model"))):
            return {("stale", "reviewer_contract_changed")}
    providers = {report["lanes"][lane]["reviewer_provider"] for lane in LANES}
    states = set()
    if len(providers) < rule["minimum_reviewer_providers"]:
        states.add(("manual_required", "reviewer_providers_not_distinct"))
    if builders is None:
        states.add(("manual_required", "builder_provider_undeclared"))
    elif len(providers - set(builders)) < rule["minimum_independent_reviewers"]:
        states.add(("manual_required", "not_enough_independent_reviewers"))
    return states


def ci_facts(rule, rows_by_name, *, base, merge_base, head, definitions_unchanged,
             base_pinned, retargeted, app_id):
    """Every required CI row must be the expected workflow's explicit success.

    A head-SHA CI result proves the integrated tree only when the head already
    contains the current base tip, so a PR that is behind stays blocked here. App and
    Check name do not say which workflow ran, so each Actions row must also be a job
    of the required workflow, and the PR may not change anything under .github. What
    that workflow runs outside .github is still the PR's own code.

    GitHub offers no immutable record of which PR, base and head an Actions run tested:
    two PRs may share a branch and commit at different times. These checks can only
    reject evidence, so a human always confirms Actions CI; it never passes by itself.
    The same holds for a dedicated App, unless the policy declares that its Check attests
    the commit itself and so does not depend on the PR or base it was started for.
    """
    evidence, states = [], set()
    if not rule["required_checks"]:
        states.add(("manual_required", "required_ci_not_configured"))
    if merge_base != base:
        states.add(("manual_required", "head_not_up_to_date_with_base"))
    for required in rule["required_checks"]:
        rows = rows_by_name.get(required["name"], [])
        if any((r.get("app") or {}).get("id") != required["app_id"] for r in rows):
            states.add(("manual_required", "ci_source_conflict"))
        own = [r for r in rows if (r.get("app") or {}).get("id") == required["app_id"]
               and r.get("head_sha") == head]
        if not own:
            states.add(("pending", "required_ci_missing"))
        if required["app_id"] == app_id:
            # This App publishes the reviews; its own Checks are not separate CI.
            states.add(("manual_required", "ci_is_this_app"))
        if required["app_id"] == ACTIONS_APP or required["commit_attestation"] is not True:
            states.add(("manual_required", "ci_pull_request_binding_unavailable"))
        if required["app_id"] == ACTIONS_APP:
            if required["workflow_path"] not in base_pinned:
                states.add(("manual_required", "ci_base_not_pinned"))
            if retargeted is not False:
                states.add(("manual_required", "pull_request_retargeted_or_unknown"))
            if any(row.get("trusted_run") is not True for row in own):
                states.add(("manual_required", "ci_provenance_unverified"))
            if definitions_unchanged is not True:
                states.add(("manual_required", "ci_definition_changed"))
        for row in own:
            if row.get("status") != "completed":
                states.add(("pending", "required_ci_running"))
            elif row.get("conclusion") != "success":
                states.add(("manual_required", "required_ci_not_success"))
        evidence.append({"name": required["name"], "app_id": required["app_id"],
                         "runs": sorted(positive(r.get("id")) for r in own)})
    return states, evidence


def decide(states):
    """Empty means every required condition held; otherwise the worst state wins."""
    for name in PRECEDENCE:
        if any(state == name for state, _reason in states):
            return name
    require(not states)
    return "pass"


def evaluate(*, pr, base, merge_base, rule, rules_digest, rows_by_name, receipts, app_id,
             controller_sha, now, shared_head=False,
             definitions_unchanged=False, base_pinned=frozenset(), retargeted=True):
    """Pure aggregate receipt for one current PR snapshot."""
    head = sha(pr["head"]["sha"])
    states, report = review_facts(receipts, app_id=app_id, base=base, head=head, now=now)
    ci_states, ci = ci_facts(rule, rows_by_name, base=base, merge_base=merge_base, head=head,
                             definitions_unchanged=definitions_unchanged,
                             base_pinned=base_pinned, retargeted=retargeted, app_id=app_id)
    states = states | ci_states
    if shared_head:
        states.add(("manual_required", "head_shared_by_multiple_pull_requests"))
    if pr.get("state") != "open":
        states.add(("closed", "pull_request_closed"))
    if pr.get("draft") is not False:
        states.add(("manual_required", "draft"))
    if pr["base"]["sha"] != base:
        states.add(("stale", "base_moved"))
    identity_digest, builders = None, declared_builders(pr)
    if report is not None:
        states |= independence_facts(report, rule, builders)
        engines = lane_engines(report["lanes"])
        accepted = [controller_sha, *rule["accepted_controller_revisions"]]
        if report.get("base_sha") != merge_base:
            states.add(("stale", "merge_base_changed"))
        if report.get("policy_digest") != rules_digest:
            states.add(("stale", "policy_changed"))
        if report.get("controller_sha") not in accepted:
            states.add(("stale", "controller_changed"))
        manifest = report.get("source_manifest_digest")
        if (engines is None or type(manifest) is not str or not DIGEST.fullmatch(manifest)
                or not SHA.fullmatch(str(report.get("controller_sha")))):
            states.add(("error", "identity_incomplete"))
        else:
            _identity, identity_digest = job_identity(
                app_id=app_id, repository_id=rule["repository_id"],
                pr_number=pr["number"], head_sha=head, base_sha=base,
                merge_base_sha=merge_base, policy_digest=rules_digest,
                controller_sha=report["controller_sha"], engines=engines,
                source_manifest_digest=manifest)
            # Compare with what the producer recorded. Recomputing alone would attribute
            # any receipt for this base and head to whichever PR is being evaluated.
            # Only the digest is published: the identity holds account-specific numbers.
            if type(report.get("identity_digest")) is not str:
                states.add(("error", "identity_not_recorded"))
            elif report["identity_digest"] != identity_digest:
                states.add(("stale", "identity_mismatch"))
    state = decide(states)
    return {"schema_version": 1, "state": state, "reasons": sorted({r for _s, r in states}),
            "pr_number": pr["number"], "head_sha": head, "base_sha": base,
            "merge_base_sha": merge_base, "policy_digest": rules_digest,
            "identity_digest": identity_digest, "required_ci": ci,
            "declared_builders": builders,
            "mode": "shadow", "merge_authorized": False}


def gate_output(receipt):
    body = canonical(receipt).decode("ascii")
    return {"title": "Merge gate (shadow): " + receipt["state"],
            "summary": "Latest-identity aggregate at one point in time. This Check never reports "
                       "success and must not be a merge requirement; a human decides every "
                       "merge.\n\n" + MARKER + body + FENCE_END}


def merge_base_of(api, full_name, base, head):
    # Page 2 of a one-commit page omits the file patches; only this SHA is used.
    data, _more = api("GET", f"/repos/{full_name}/compare/{base}...{head}?per_page=1&page=2")
    require(type(data) is dict)
    return sha(data["merge_base_commit"]["sha"])


def branch_tip(api, full_name, branch):
    data = object_api(api, "GET", f"/repos/{full_name}/branches/{quote(branch, safe='')}")
    return sha(data["commit"]["sha"])


def publish(api, full_name, receipt, *, app_id, maximum, now):
    """Append only when the decision changed. Never edits an earlier Check."""
    head, output = receipt["head_sha"], gate_output(receipt)
    external = "gate-v1:" + digest(receipt).split(":", 1)[1]
    status, conclusion = CHECK_STATES[receipt["state"]]
    rows = checks(api, full_name, head, quote(GATE, safe=""), maximum)
    own = [r for r in rows if (r.get("app") or {}).get("id") == app_id]
    if own:
        last = max(own, key=lambda r: positive(r.get("id")))
        if (last.get("external_id"), last.get("status"), last.get("conclusion")) == (
                external, status, conclusion):
            return False
    extra = {"status": status}
    if conclusion is not None:
        extra.update(conclusion=conclusion, completed_at=stamp(now))
    create_check(api, full_name, GATE, head, external, output, **extra)
    return True


def github_tree(api, full_name, commit):
    """Object ID of the commit's .github directory, or None if it has none."""
    data = object_api(api, "GET", f"/repos/{full_name}/git/trees/{commit}")
    require(type(data.get("tree")) is list and data.get("truncated") is False)
    found = [e for e in data["tree"] if type(e) is dict and e.get("path") == ".github"]
    require(len(found) <= 1)
    return (found[0].get("type"), sha(found[0].get("sha"))) if found else None


def listing(api, path, key):
    """One complete page, or an error: a partial listing proves nothing."""
    data, more = api("GET", path)
    require(type(data) is dict and type(data.get(key)) is list and not more
            and data.get("total_count") == len(data[key]) <= 100)
    return data[key]


def workflow_text(api, full_name, path, commit):
    """The workflow file at a commit, or None if it is not one plain readable file."""
    data = object_api(api, "GET", f"/repos/{full_name}/contents/{path}?ref={commit}")
    if (data.get("type") != "file" or data.get("path") != path or data.get("encoding") != "base64"
            or type(data.get("content")) is not str or len(data["content"]) > 400000):
        return None
    try:
        return base64.b64decode(data["content"].replace("\n", ""), validate=True).decode("utf-8")
    except ValueError:
        return None


def was_retargeted(api, full_name, number):
    """False only if a complete event list shows that the base never changed."""
    rows, more = api("GET", f"/repos/{full_name}/issues/{number}/events?per_page=100")
    require(type(rows) is list and all(type(row) is dict for row in rows))
    return bool(more or len(rows) >= 100
                or any(row.get("event") in ("base_ref_changed", "automatic_base_change_succeeded",
                                            "base_ref_force_pushed") for row in rows))


def associated(rows, pr):
    """False if GitHub names any other PR or base. A match is no proof: it can change later."""
    return type(rows) is list and all(
        type(row) is dict and row.get("number") == pr["number"]
        and type(row.get("base")) is dict and row["base"].get("ref") == pr["base"]["ref"]
        and type(row.get("head")) is dict and row["head"].get("sha") == pr["head"]["sha"]
        for row in rows)


def trusted_run(api, full_name, row, required, head, repository_id, pr):
    """False unless this Check is a job of the required workflow's own run on this head.

    A Check created through the API can carry any name and lands in an arbitrary suite
    of the same App, so the suite is not enough: the Check must be one of the run's jobs.
    """
    suite = row.get("check_suite")
    if type(suite) is not dict or type(suite.get("id")) is not int:
        return False
    runs = listing(api, f"/repos/{full_name}/actions/runs?check_suite_id={positive(suite['id'])}"
                   "&per_page=100", "workflow_runs")
    if len(runs) != 1:
        return False
    run = runs[0]
    if (run.get("path") != required["workflow_path"] or run.get("event") != "pull_request"
            or run.get("head_sha") != head or run.get("status") != "completed"
            or (run.get("repository") or {}).get("id") != repository_id
            or (run.get("head_repository") or {}).get("id") != repository_id
            or run.get("head_branch") != pr["head"]["ref"]
            or utc(run.get("created_at")) < utc(pr["created_at"])
            or not associated(run.get("pull_requests"), pr)):
        return False
    jobs = listing(api, f"/repos/{full_name}/actions/runs/{positive(run.get('id'))}/jobs"
                   "?filter=latest&per_page=100", "jobs")
    return any(job.get("id") == row.get("id") and job.get("name") == row.get("name")
               and job.get("head_sha") == head and job.get("status") == row.get("status")
               and job.get("conclusion") == row.get("conclusion") for job in jobs)


def required_rows(api, full_name, required, head, repository_id, pr):
    rows = latest(api, full_name, head, required["name"])
    if required["app_id"] != ACTIONS_APP:
        return rows
    return [{**row, "trusted_run": trusted_run(api, full_name, row, required, head, repository_id, pr)}
            if (row.get("app") or {}).get("id") == ACTIONS_APP else row for row in rows]


def evaluate_current(api, pr, rule, rules_digest, *, limits, default_branch, app_id,
                     controller_sha, shared_head, now):
    full_name, head = rule["full_name"], sha(pr["head"]["sha"])
    tip = branch_tip(api, full_name, default_branch)
    receipt = evaluate(
        pr=pr, base=tip, merge_base=merge_base_of(api, full_name, tip, head), rule=rule,
        rules_digest=rules_digest, app_id=app_id,
        controller_sha=controller_sha, now=now, shared_head=shared_head,
        receipts=checks(api, full_name, head, RECEIPT, limits["target_receipts"]),
        definitions_unchanged=(github_tree(api, full_name, tip)
                               == github_tree(api, full_name, head)),
        base_pinned=frozenset(path for path in {
            c["workflow_path"] for c in rule["required_checks"] if c["workflow_path"] is not None}
            if pinned_to_base(workflow_text(api, full_name, path, tip), default_branch)),
        retargeted=was_retargeted(api, full_name, positive(pr["number"])),
        rows_by_name={c["name"]: required_rows(api, full_name, c, head, rule["repository_id"], pr)
                      for c in rule["required_checks"]})
    # Final readback immediately before the only write.
    saved = object_api(api, "GET", f"/repos/{full_name}/pulls/{pr['number']}")
    if (saved.get("state") != pr["state"] or saved.get("draft") != pr["draft"]
            or saved["head"]["sha"] != head or saved["head"].get("ref") != pr["head"]["ref"]
            or saved["base"]["sha"] != pr["base"]["sha"]
            or saved["base"].get("ref") != pr["base"]["ref"]
            or declared_builders(saved) != declared_builders(pr)
            or branch_tip(api, full_name, default_branch) != tip):
        receipt.update(state="stale", reasons=sorted({*receipt["reasons"],
                                                      "changed_during_evaluation"}))
    return receipt


def run_repository(api, rule, policy, *, limits, pulls, default_branch, app_id,
                   controller_sha, now):
    """Evaluate and publish every same-repository PR of one enrolled repository."""
    full_name = rule["full_name"]
    rules_digest = policy_digest(policy, full_name)
    counts, results = {}, []
    heads = [pr["head"]["sha"] for pr in pulls]
    published = set()
    for pr in sorted(pulls, key=lambda pr: pr["number"]):
        head_repo = pr["head"].get("repo")
        if (pr["base"]["ref"] != default_branch or type(head_repo) is not dict
                or head_repo.get("full_name") != full_name):
            # No gate Check: a required check that never appears keeps blocking.
            counts["manual_required"] = counts.get("manual_required", 0) + 1
            continue
        head = sha(pr["head"]["sha"])
        if head in published:
            # One commit carries one gate; it already says manual_required.
            counts["manual_required"] = counts.get("manual_required", 0) + 1
            continue
        published.add(head)
        try:
            receipt = evaluate_current(
                api, pr, rule, rules_digest, limits=limits, default_branch=default_branch,
                app_id=app_id, now=now,
                controller_sha=controller_sha, shared_head=heads.count(head) > 1)
        except Exception:
            # Unreadable evidence must replace an earlier decision while it can be written.
            receipt = {"schema_version": 1, "state": "error", "reasons": ["evaluation_failed"],
                       "pr_number": pr["number"], "head_sha": head, "mode": "shadow",
                       "merge_authorized": False}
        publish(api, full_name, receipt, app_id=app_id, maximum=limits["target_receipts"], now=now)
        counts[receipt["state"]] = counts.get(receipt["state"], 0) + 1
        results.append(receipt)
    return counts, results


def latest(api, full_name, head, name):
    # One latest row per check suite: every producer of this name must agree.
    data, more = api("GET", f"/repos/{full_name}/commits/{head}/check-runs?"
                     f"check_name={quote(name, safe='')}&filter=latest&per_page=100&page=1")
    require(type(data) is dict and type(data.get("check_runs")) is list and not more
            and data.get("total_count") == len(data["check_runs"]))
    return data["check_runs"]
