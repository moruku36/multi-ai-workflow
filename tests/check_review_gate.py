"""Offline cases for the aggregate gate. No network, provider or target code."""
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re
import sys
import unittest
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import _central_review_hub_engine as engine
import _central_review_hub_support as support
import review_contracts as contracts
import review_merge_gate as gate

NOW = support.utc("2030-01-02T12:00:00Z")
BASE, HEAD, CONTROLLER = "a" * 40, "b" * 40, "9" * 40
REPO = contracts.OWNER + "/sample-project"
APP, CI_APP = 77, 15368
LIMITS = support.load_config()["limits"]


def rule(**changes):
    return {"full_name": REPO, "repository_id": 200, "minimum_reviewer_providers": 2,
            "minimum_independent_reviewers": 1,
            "required_checks": [{"name": "unit tests", "app_id": CI_APP}],
            "accepted_controller_revisions": [], **changes}


def policy(**changes):
    return contracts.validate_policy({"schema_version": 1, "gate_mode": "shadow",
                                      "repositories": [rule(**changes)]})


def receipt(rules=None, base=BASE, head=HEAD, merge_base=BASE, **changes):
    binding = {"base_tip_sha": base, "base_sha": merge_base, "head_sha": head,
               "diff_sha256": "d" * 64}
    lane = {**binding, "status": "completed", "reviewer_provider": "xiaomi",
            "reviewer_model": "mimo-v2.6-pro", "finding_count": 0, "gap_count": 0}
    report = {**binding, "schema_version": 1, "status": "BOTH_RECORDED_NOT_ACCEPTED",
              "merge_authorized": False, "controller_sha": CONTROLLER,
              "policy_digest": contracts.policy_digest(rules or policy(), REPO),
              "source_manifest_digest": "sha256:" + "e" * 64,
              "lanes": {"alibaba": {**lane, "binary_sha256": "1" * 64},
                        "cloudflare": {**lane, "reviewer_provider": "openai",
                                       "reviewer_model": "gpt-6.1-terra",
                                       "skill_revision": "2" * 40}}, **changes}
    return report


def receipt_row(report, app=APP, identity=None, **changes):
    return {"id": 1, "name": support.RECEIPT, "app": {"id": app}, "head_sha": HEAD,
            "external_id": identity or BASE + ":" + HEAD, "status": "completed",
            "conclusion": "success", "started_at": support.stamp(NOW),
            "output": engine.check_summary(report, 48000), **changes}


def ci_row(identity=10, app=CI_APP, **changes):
    return {"id": identity, "name": "unit tests", "app": {"id": app}, "head_sha": HEAD,
            "status": "completed", "conclusion": "success", **changes}


def labels(*names):
    return [{"name": name} for name in names]


def pull(number=7, head=HEAD, base=BASE, **changes):
    return {"number": number, "state": "open", "draft": False,
            "labels": labels("builder:anthropic", "bug"),
            "base": {"sha": base, "ref": "main"},
            "head": {"sha": head, "ref": "feature", "repo": {"full_name": REPO}}, **changes}


def evaluate(rules=None, receipts=None, ci=None, pr=None, merge_base=BASE, base=BASE, **changes):
    rules = rules or policy()
    return gate.evaluate(
        pr=pr or pull(), base=base, merge_base=merge_base, rule=rules["repositories"][0],
        rules_digest=contracts.policy_digest(rules, REPO),
        rows_by_name={"unit tests": [ci_row()] if ci is None else ci},
        receipts=[receipt_row(receipt(rules))] if receipts is None else receipts,
        app_id=APP, installation_id=100, controller_sha=CONTROLLER, now=NOW, **changes)


class DecisionCases(unittest.TestCase):
    def check(self, result, state, *reasons):
        self.assertEqual(result["state"], state, result["reasons"])
        for reason in reasons:
            self.assertIn(reason, result["reasons"])
        self.assertFalse(result["merge_authorized"])

    def test_pass_needs_every_condition(self):
        result = evaluate()
        self.check(result, "pass")
        self.assertEqual(result["reasons"], [])
        self.assertRegex(result["identity_digest"], r"\Asha256:[0-9a-f]{64}\Z")
        self.assertEqual(result["required_ci"][0]["runs"], [10])

    def test_one_reviewer_must_differ_from_every_declared_builder(self):
        def built_by(*names, **changes):
            return evaluate(policy(**changes), pr=pull(labels=labels(*names)))

        for builder in ("anthropic", "google", "human", "automation", "openai", "xiaomi"):
            self.check(built_by("builder:" + builder), "pass")
        self.assertEqual(built_by("builder:openai")["declared_builders"], ["openai"])
        # Both reviewers built it: nobody independent is left.
        self.check(built_by("builder:openai", "builder:xiaomi"), "manual_required",
                   "not_enough_independent_reviewers")
        self.check(built_by("builder:openai", "builder:anthropic"), "pass")
        # A stricter policy requires both reviewers to differ from the builder.
        self.check(built_by("builder:openai", minimum_independent_reviewers=2),
                   "manual_required", "not_enough_independent_reviewers")
        self.check(built_by("builder:anthropic", minimum_independent_reviewers=2), "pass")

    def test_undeclared_or_invalid_builder_is_never_independent(self):
        for value in ([], labels("bug"), labels("builder:"), labels("builder:unknown"),
                      labels("builder:anthropic", "builder:unknown"), labels("Builder:openai"),
                      None, [{"name": None}], ["builder:anthropic"]):
            self.check(evaluate(pr=pull(labels=value)), "manual_required",
                       "builder_provider_undeclared")

    def test_receipts_from_another_reviewer_contract_are_stale(self):
        for lane, change in (("cloudflare", {"reviewer_provider": "xiaomi",
                                             "reviewer_model": "mimo-v2.6-pro"}),
                             ("cloudflare", {"reviewer_model": "gpt-6.1-terra-mini"}),
                             ("cloudflare", {"reviewer_model": "gpt-6.2-sol"}),
                             ("alibaba", {"reviewer_model": "mimo-v2.6-pro-2026-11-01"})):
            report = receipt()
            report["lanes"][lane].update(change)
            self.check(evaluate(receipts=[receipt_row(report)]), "stale",
                       "reviewer_contract_changed")
        dated = receipt()
        dated["lanes"]["cloudflare"]["reviewer_model"] = "gpt-6.1-terra-2026-10-01"
        self.check(evaluate(receipts=[receipt_row(dated)]), "pass")

    def test_ci_failure_skip_missing_and_impersonation_never_pass(self):
        for conclusion in ("failure", "neutral", "skipped", "cancelled", "timed_out", None):
            self.check(evaluate(ci=[ci_row(conclusion=conclusion)]), "manual_required",
                       "required_ci_not_success")
        self.check(evaluate(ci=[]), "pending", "required_ci_missing")
        self.check(evaluate(ci=[ci_row(status="in_progress", conclusion=None)]), "pending")
        self.check(evaluate(ci=[ci_row(), ci_row(11, app=99)]), "manual_required",
                   "ci_source_conflict")
        self.check(evaluate(ci=[ci_row(app=99)]), "pending", "ci_source_conflict")
        self.check(evaluate(ci=[ci_row(head_sha="c" * 40)]), "pending", "required_ci_missing")
        # A second suite with the same name must also succeed.
        self.check(evaluate(ci=[ci_row(), ci_row(11, conclusion="failure")]), "manual_required")
        self.check(evaluate(policy(required_checks=[])), "manual_required",
                   "required_ci_not_configured")

    def test_receipt_source_and_outcome_failures(self):
        self.check(evaluate(receipts=[]), "pending", "review_not_recorded")
        good = receipt_row(receipt())
        self.check(evaluate(receipts=[receipt_row(receipt(), app=99)]), "manual_required",
                   "receipt_source_conflict")
        self.check(evaluate(receipts=[good, {**good, "id": 2}]), "error", "duplicate_receipts")
        self.check(evaluate(receipts=[receipt_row(receipt(), identity="c" * 40 + ":" + HEAD)]),
                   "stale", "receipt_for_other_base")
        running = {**good, "status": "in_progress", "conclusion": None}
        self.check(evaluate(receipts=[running]), "running")
        running["started_at"] = support.stamp(NOW - timedelta(hours=1))
        self.check(evaluate(receipts=[running]), "error", "review_outcome_unknown")
        for status, state in (("STALE_OR_UNVERIFIABLE", "stale"), ("INCOMPLETE", "error"),
                              ("SOURCE_BLOCKED_OR_UNKNOWN", "manual_required"),
                              ("anything", "error")):
            self.check(evaluate(receipts=[receipt_row(receipt(status=status))]), state)
        for summary in ("", "```json\n{}\n```", "```json\n{\"lanes\":1}\n```", None):
            self.check(evaluate(receipts=[{**good, "output": {"summary": summary}}]), "error",
                       "receipt_malformed")

    def test_findings_gaps_and_broken_lanes(self):
        report = receipt()
        report["lanes"]["alibaba"]["finding_count"] = 1
        self.check(evaluate(receipts=[receipt_row(report)]), "findings", "findings_unresolved")
        report = receipt()
        report["lanes"]["cloudflare"]["gap_count"] = 1
        self.check(evaluate(receipts=[receipt_row(report)]), "manual_required")
        for lane, change in (("alibaba", {"finding_count": True}),
                             ("alibaba", {"diff_sha256": "0" * 64}),
                             ("cloudflare", {"status": "FAILED_OR_UNKNOWN"})):
            report = receipt()
            report["lanes"][lane].update(change)
            self.check(evaluate(receipts=[receipt_row(report)]), "error")
        report = receipt()
        del report["lanes"]["cloudflare"]
        self.check(evaluate(receipts=[receipt_row(report)]), "error")
        report = receipt()
        report["lanes"]["alibaba"].pop("binary_sha256")
        self.check(evaluate(receipts=[receipt_row(report)]), "error", "identity_incomplete")

    def test_any_identity_change_is_stale(self):
        self.check(evaluate(pr=pull(base="c" * 40)), "stale", "base_moved")
        self.check(evaluate(merge_base="c" * 40), "stale", "merge_base_changed",
                   "head_not_up_to_date_with_base")
        other = policy(required_checks=[{"name": "unit tests", "app_id": CI_APP},
                                        {"name": "lint", "app_id": CI_APP}])
        self.check(evaluate(other, receipts=[receipt_row(receipt())]), "stale", "policy_changed")
        old = receipt(controller_sha="8" * 40)
        self.check(evaluate(receipts=[receipt_row(old)]), "stale", "controller_changed")
        allowed = policy(accepted_controller_revisions=["8" * 40])
        self.check(evaluate(allowed, receipts=[receipt_row(old)]), "pass")

    def test_closed_draft_and_shared_heads(self):
        self.check(evaluate(pr=pull(state="closed")), "closed")
        self.check(evaluate(pr=pull(draft=True)), "manual_required", "draft")
        self.check(evaluate(shared_head=True), "manual_required")

    def test_states_never_map_to_neutral_or_skipped(self):
        self.assertEqual(set(contracts.CHECK_STATES), {*gate.PRECEDENCE, "pass"})
        self.assertEqual([s for s, v in contracts.CHECK_STATES.items() if v[1] == "success"],
                         ["pass"])
        for _status, conclusion in contracts.CHECK_STATES.values():
            self.assertNotIn(conclusion, ("neutral", "skipped"))


class ContractCases(unittest.TestCase):
    def test_policy_rejects_ambiguity(self):
        for change in ({"full_name": "someone/else"}, {"repository_id": True},
                       {"minimum_reviewer_providers": 0}, {"minimum_independent_reviewers": 3},
                       {"builder_provider": "anthropic"},
                       {"required_checks": [{"name": contracts.GATE, "app_id": 1}]},
                       {"required_checks": [{"name": "a", "app_id": 1}] * 2},
                       {"accepted_controller_revisions": ["main"]}, {"extra": 1}):
            with self.assertRaises(contracts.ContractError):
                policy(**change)
        with self.assertRaises(contracts.ContractError):
            contracts.validate_policy({"schema_version": 1, "gate_mode": "enforce",
                                       "repositories": []})

    def test_identity_and_manifest_are_deterministic_and_sensitive(self):
        values = dict(installation_id=1, repository_id=2, pr_number=3, head_sha=HEAD,
                      base_sha=BASE, merge_base_sha=BASE, policy_digest="sha256:" + "1" * 64,
                      controller_sha=CONTROLLER, engines={"bug": "a", "security": "b"},
                      source_manifest_digest="sha256:" + "2" * 64)
        first = contracts.job_identity(**values)[1]
        self.assertEqual(first, contracts.job_identity(**values)[1])
        for key, value in (("pr_number", 4), ("head_sha", "c" * 40), ("base_sha", "c" * 40),
                           ("merge_base_sha", "c" * 40), ("controller_sha", "c" * 40),
                           ("engines", {"bug": "a", "security": "c"})):
            self.assertNotEqual(first, contracts.job_identity(**{**values, key: value})[1])
        sources = {"b.py": [None, "x\n"], "a.py": ["x\n", None], "c.py": ["1", "2"]}
        manifest = contracts.source_manifest(sources)
        self.assertEqual([(e["path"], e["status"]) for e in manifest["entries"]],
                         [("a.py", "deleted"), ("b.py", "added"), ("c.py", "modified")])
        oid = hashlib.sha1(b"blob 2" + bytes(1) + b"x\n").hexdigest()
        self.assertEqual(manifest["entries"][1]["after_oid"], oid)
        self.assertNotEqual(manifest["digest"],
                            contracts.source_manifest({**sources, "c.py": ["1", "3"]})["digest"])


class FakeGitHub:
    def __init__(self):
        self.pulls, self.tip, self.merge_base = [pull()], BASE, BASE
        self.rows = {support.RECEIPT: [receipt_row(receipt())], "unit tests": [ci_row()],
                     contracts.GATE: []}
        self.writes, self.fail = [], None

    def __call__(self, method, path, payload=None):
        parsed = urlsplit(path)
        if self.fail and self.fail in path:
            raise OSError("offline")
        suffix = parsed.path[len("/repos/" + REPO):]
        if method == "POST" and suffix == "/check-runs":
            row = {"conclusion": None, **deepcopy(payload), "id": 500 + len(self.writes),
                   "app": {"id": APP}}
            self.writes.append(row)
            self.rows[contracts.GATE].append(row)
            return deepcopy(row), False
        assert method == "GET", (method, path)
        if suffix.startswith("/check-runs/"):
            return deepcopy(next(w for w in self.writes if str(w["id"]) == suffix[12:])), False
        if suffix == "/branches/main":
            return {"commit": {"sha": self.tip}}, False
        if suffix.startswith("/compare/"):
            return {"merge_base_commit": {"sha": self.merge_base}}, True
        if re.fullmatch(r"/pulls/[0-9]+", suffix):
            return deepcopy(next(p for p in self.pulls if str(p["number"]) == suffix[7:])), False
        if suffix.endswith("/check-runs"):
            name = unquote(parse_qs(parsed.query)["check_name"][0])
            rows = deepcopy(self.rows[name])
            return {"total_count": len(rows), "check_runs": rows}, False
        raise AssertionError(path)


class PublicationCases(unittest.TestCase):
    def run_gate(self, api, pulls=None):
        rules = policy()
        return gate.run_repository(
            api, rules["repositories"][0], rules, limits=LIMITS,
            pulls=deepcopy(api.pulls if pulls is None else pulls), default_branch="main",
            app_id=APP, installation_id=100, controller_sha=CONTROLLER, now=NOW)

    def last(self, api):
        row = api.writes[-1]
        return row["status"], row["conclusion"], json.loads(
            row["output"]["summary"].split("```json\n")[1].rsplit("\n```")[0])

    def test_publishes_once_and_supersedes_a_success_when_the_base_moves(self):
        api = FakeGitHub()
        self.assertEqual(self.run_gate(api)[0], {"pass": 1})
        self.assertEqual(self.last(api)[:2], ("completed", "success"))
        self.run_gate(api)
        self.assertEqual(len(api.writes), 1)  # Unchanged decision: no new Check.
        api.tip = "c" * 40
        self.assertEqual(self.run_gate(api)[0], {"stale": 1})
        self.assertEqual(self.last(api)[:2], ("completed", "failure"))
        self.assertEqual(len(api.writes), 2)
        self.assertEqual(api.writes[0]["conclusion"], "success")  # Append-only history.

    def test_unreadable_evidence_replaces_an_earlier_success(self):
        api = FakeGitHub()
        self.run_gate(api)
        api.fail = "/compare/"
        self.assertEqual(self.run_gate(api)[0], {"error": 1})
        self.assertEqual(self.last(api)[1], "failure")
        self.assertEqual(self.last(api)[2]["reasons"], ["evaluation_failed"])

    def test_change_during_evaluation_is_never_published_as_success(self):
        api = FakeGitHub()
        seen = deepcopy(api.pulls)
        api.pulls[0]["draft"] = True
        self.assertEqual(self.run_gate(api, seen)[0], {"stale": 1})
        api = FakeGitHub()
        seen = deepcopy(api.pulls)
        api.pulls[0]["labels"] = []
        self.assertEqual(self.run_gate(api, seen)[0], {"stale": 1})

    def test_fork_and_non_default_pull_requests_get_no_gate_check(self):
        api = FakeGitHub()
        fork = pull(8, "c" * 40)
        fork["head"]["repo"] = {"full_name": "someone/sample-project"}
        deleted = pull(9, "d" * 40)
        deleted["head"]["repo"] = None
        release = pull(10, "e" * 40)
        release["base"]["ref"] = "release"
        self.assertEqual(self.run_gate(api, [fork, deleted, release])[0],
                         {"manual_required": 3})
        self.assertEqual(api.writes, [])

    def test_shared_head_publishes_one_manual_gate(self):
        api = FakeGitHub()
        api.pulls.append(pull(8))
        self.assertEqual(self.run_gate(api)[0], {"manual_required": 2})
        self.assertEqual(len(api.writes), 1)
        self.run_gate(api)
        self.assertEqual(len(api.writes), 1)

    def test_lost_write_acknowledgment_raises(self):
        api = FakeGitHub()

        def lost(method, path, payload=None):
            result = api(method, path, payload)
            if method == "POST":
                raise TimeoutError("offline")
            return result

        with self.assertRaises(engine.CheckWriteFailure):
            lost.pulls, lost.writes = api.pulls, api.writes
            self.run_gate(lost)
        self.assertEqual(len(api.writes), 1)


if __name__ == "__main__":
    unittest.main()
