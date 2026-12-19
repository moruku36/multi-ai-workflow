"""Pure review data contracts: policy, identity, manifest and Check mapping.

No network, credentials or provider import. Design: docs/global-review-design.ja.md
sections 4 and 5. Unknown values stay unknown; nothing here grants merge authority.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

ROOT = Path(__file__).resolve().parents[1]
OWNER = "moruku36"
GATE = "global-review/merge-gate"
SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
ACTIONS_APP = 15368  # GitHub Actions: every workflow in a repository shares this App.
WORKFLOW = re.compile(r"\.github/workflows/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}\.ya?ml\Z")
# Checks this system publishes itself. None of them can be evidence of separate CI.
OWN_CHECKS = frozenset((GATE, "dual-review-receipt", "dual-review-run", "central-review-reservation-v1"))
NAME = re.compile(re.escape(OWNER) + r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")

# Internal state -> (Check status, conclusion). success, neutral and skipped never appear:
# GitHub may treat each as a satisfied required check. This gate is re-evaluated by
# polling, so a published success could outlive its evidence (GATE-2); "pass" is
# therefore information for a human and can never satisfy a merge requirement.
CHECK_STATES = {
    "pending": ("queued", None),
    "running": ("in_progress", None),
    "pass": ("completed", "action_required"),
    "findings": ("completed", "action_required"),
    "manual_required": ("completed", "action_required"),
    "error": ("completed", "failure"),
    "stale": ("completed", "failure"),
    "closed": ("completed", "cancelled"),
}


def receipt_conclusion(*, stale: bool, complete: bool, findings: int, gaps: int) -> str:
    """Conclude a review receipt, not the independent merge gate."""
    if stale or not complete:
        return "failure"
    return "action_required" if findings or gaps else "success"


class ContractError(ValueError):
    """Deliberately carries no input text."""


def require(ok):
    if not ok:
        raise ContractError()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False).encode("ascii")


def digest(value):
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def positive(value):
    require(type(value) is int and value > 0)
    return value


def validate_policy(policy):
    require(type(policy) is dict and set(policy) == {
        "schema_version", "gate_mode", "repositories"})
    require(type(policy["schema_version"]) is int and policy["schema_version"] == 1)
    require(policy["gate_mode"] in ("off", "shadow"))
    rows = policy["repositories"]
    require(type(rows) is list and len(rows) <= 250)
    names, ids = set(), set()
    for row in rows:
        require(type(row) is dict and set(row) == {
            "full_name", "repository_id", "minimum_reviewer_providers",
            "minimum_independent_reviewers", "required_checks",
            "accepted_controller_revisions"})
        require(type(row["full_name"]) is str and NAME.fullmatch(row["full_name"]))
        require(row["full_name"].lower() not in names and positive(row["repository_id"]) not in ids)
        names.add(row["full_name"].lower())
        ids.add(row["repository_id"])
        for key in ("minimum_reviewer_providers", "minimum_independent_reviewers"):
            require(type(row[key]) is int and 1 <= row[key] <= 2)
        checks = row["required_checks"]
        require(type(checks) is list and len(checks) <= 20)
        seen = set()
        for check in checks:
            require(type(check) is dict and set(check) == {
                "name", "app_id", "workflow_path", "commit_attestation"})
            name = check["name"]
            require(type(name) is str and 0 < len(name) <= 200 and name.isprintable()
                    and name not in OWN_CHECKS and name not in seen)
            seen.add(name)
            positive(check["app_id"])
            # Actions Checks need the exact workflow; any other App has none to name. Only a
            # dedicated App can be declared to test the commit itself, whatever the PR or base.
            require(type(check["commit_attestation"]) is bool
                    and not (check["commit_attestation"] and check["app_id"] == ACTIONS_APP))
            path = check["workflow_path"]
            require(type(path) is str and WORKFLOW.fullmatch(path) if check["app_id"] == ACTIONS_APP
                    else path is None)
        revisions = row["accepted_controller_revisions"]
        require(type(revisions) is list and len(revisions) <= 20
                and all(type(r) is str and SHA.fullmatch(r) for r in revisions))
    return policy


def load_policy():
    # Trusted checkout only: no alternate path, environment path or symlink.
    path = ROOT / "config" / "review-policy.json"
    require(not path.parent.is_symlink() and not path.is_symlink())
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 65536)
        raw = stream.read(65537)
    require(len(raw) <= 65536)

    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result)
            result[key] = value
        return result

    return validate_policy(json.loads(raw, object_pairs_hook=pairs,
                                      parse_constant=lambda _value: require(False)))


def enrolled(policy, full_name):
    for row in policy["repositories"] if policy else ():
        if row["full_name"].lower() == full_name.lower():
            return row
    return None


def pinned_to_base(text, branch):
    """True only if this workflow file plainly limits pull_request runs to one base branch.

    Deliberately not a YAML parser: one literal block form is accepted and anything else
    (quoted or duplicate keys, anchors, flow style, extra documents) is not proof.
    """
    if type(text) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", branch):
        return False
    lines = text.replace("\r\n", "\n").split("\n")
    if "\t" in text or "\r" in text.replace("\r\n", "") or any(
            line.startswith(("---", "...", "%", "?", "'", '"')) for line in lines):
        return False
    starts = [i for i, line in enumerate(lines) if re.match(r"(on|true|On|ON)\s*:", line)]
    if len(starts) != 1 or lines[starts[0]] != "on:":
        return False
    block = []
    for line in lines[starts[0] + 1:]:
        if line and not line.startswith((" ", "#")):
            break
        if line.strip() and not line.lstrip().startswith("#"):
            block.append(line)
    if any(re.search(r"[&*!{}<>|?'\"]", line) for line in block):
        return False
    keys = [i for i, line in enumerate(block) if re.match(r" *pull_request\s*:", line)]
    if len(keys) != 1 or block[keys[0]] != "  pull_request:":
        return False
    body = []
    for line in block[keys[0] + 1:]:
        if not line.startswith("    "):
            break
        body.append(line)
    branches = [line for line in body if re.match(r" *branches", line)]
    types = [line for line in body if re.match(r" *types", line)]
    # Path filters and anything else unexpected could suppress the run for this change.
    if (branches != [f"    branches: [{branch}]"] or len(types) > 1
            or len(body) != len(branches) + len(types)):
        return False
    if types:
        # Opening and pushing must both start a run, or an older one could stand alone.
        found = re.fullmatch(r"    types: \[([a-z_, ]+)\]", types[0])
        return found is not None and {"opened", "synchronize"} <= set(found[1].replace(" ", "").split(","))
    return True


def policy_digest(policy, full_name):
    """Digest of the rules a receipt was produced under, or None if not enrolled.

    gate_mode and the reviewed controller allow-list are operational: changing
    them alone must not invalidate recorded evidence.
    """
    row = enrolled(policy, full_name)
    if row is None:
        return None
    return digest({"schema_version": policy["schema_version"],
                   "rules": {key: value for key, value in row.items()
                             if key != "accepted_controller_revisions"}})


def blob(text):
    if text is None:
        return None, 0
    raw = text.encode("utf-8")
    header = b"blob %d" % len(raw) + bytes(1)
    return hashlib.sha1(header + raw).hexdigest(), len(raw)


def source_manifest(snapshots):
    """Every path with its before/after Git blob OID and size, plus one digest.

    Input is the all-or-nothing result of automatic_dual_review.collect(), which
    already rejects any mode other than 100644. Renames stay delete + add.
    """
    require(type(snapshots) is dict and snapshots)
    entries = []
    for path in sorted(snapshots):
        before, after = snapshots[path]
        require(before is not None or after is not None)
        (old, old_size), (new, new_size) = blob(before), blob(after)
        entries.append({"path": path, "mode": "100644",
                        "status": "added" if old is None else
                                  "deleted" if new is None else "modified",
                        "before_oid": old, "after_oid": new,
                        "before_bytes": old_size, "after_bytes": new_size})
    return {"entries": entries, "digest": digest(entries)}


def lane_engines(lanes):
    """Pinned engine identities recorded by two completed lanes, or None."""
    try:
        bug, security = lanes["alibaba"], lanes["cloudflare"]
        require(re.fullmatch(r"[0-9a-f]{64}", bug["binary_sha256"]))
        require(SHA.fullmatch(security["skill_revision"]))
        models = bug["reviewer_model"], security["reviewer_model"]
        require(all(type(m) is str and re.fullmatch(r"[a-z0-9._-]{1,64}", m) for m in models))
        return {"bug": "opencodereview:" + bug["binary_sha256"] + ":" + models[0],
                "security": "cloudflare-guidance:" + security["skill_revision"] + ":" + models[1]}
    except Exception:
        return None


def job_identity(*, app_id, repository_id, pr_number, head_sha, base_sha,
                 merge_base_sha, policy_digest, controller_sha, engines,
                 source_manifest_digest):
    """Design section 5 projection. Transport and display metadata stay out.

    The App ID stands in for the installation: it is public on every Check, while an
    installation ID is account-specific and would appear in step environments and logs.
    """
    for value in (app_id, repository_id, pr_number):
        positive(value)
    for value in (head_sha, base_sha, merge_base_sha, controller_sha):
        require(type(value) is str and SHA.fullmatch(value))
    for value in (policy_digest, source_manifest_digest):
        require(type(value) is str and DIGEST.fullmatch(value))
    require(type(engines) is dict and set(engines) == {"bug", "security"}
            and all(type(v) is str and 0 < len(v) <= 200 for v in engines.values()))
    identity = {"schema_version": 3, "app_id": app_id,
                "repository_id": repository_id, "pr_number": pr_number,
                "head_sha": head_sha, "base_sha": base_sha,
                "merge_base_sha": merge_base_sha, "policy_digest": policy_digest,
                "controller_sha": controller_sha, "engines": engines,
                "source_manifest_digest": source_manifest_digest}
    return identity, digest(identity)


def pr_coverage(pr, *, full_name, default_branch, since):
    """(class, reason) for one open PR. Nothing is dropped from the denominator."""
    if pr.get("draft") is not False:
        return "deferred", "draft"
    base, head = pr.get("base"), pr.get("head")
    if type(base) is not dict or type(head) is not dict:
        return "manual_required", "invalid_record"
    head_repo = head.get("repo")
    if type(head_repo) is not dict:
        return "manual_required", "head_repository_missing"
    if head_repo.get("full_name") != full_name or head_repo.get("fork") is not False:
        return "manual_required", "fork_head"
    if base.get("ref") != default_branch:
        return "manual_required", "non_default_base"
    if since is None:
        return "deferred", "cutoff_unset"
    if any(type(pr.get(field)) is not str or pr[field] <= since
           for field in ("created_at", "updated_at")):
        return "manual_required", "before_cutoff"
    return "candidate", "eligible"
