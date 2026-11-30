"""Offline cases for the aggregate gate. No network, provider or target code."""
from copy import deepcopy
from datetime import timedelta
import base64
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
APP, CI_APP, OTHER_CI = 77, contracts.ACTIONS_APP, 901  # OTHER_CI is a dedicated CI App.
BINDING = "ci_pull_request_binding_unavailable"
PATH = ".github/workflows/tests.yml"
PINNED = """name: Tests

# Comment
on:
  pull_request:
    branches: [main]
    types: [opened, synchronize, reopened]

permissions:
  contents: read
"""
LIMITS = support.load_config()["limits"]


def rule(**changes):
    return {"full_name": REPO, "repository_id": 200, "minimum_reviewer_providers": 2,
            "minimum_independent_reviewers": 1,
            "required_checks": [{"name": "unit tests", "app_id": OTHER_CI, "workflow_path": None,
                                 "commit_attestation": True}],
            "accepted_controller_revisions": [], **changes}


def actions_policy():
    return policy(required_checks=[{"name": "unit tests", "app_id": CI_APP, "workflow_path": PATH, "commit_attestation": False}])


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
    if "identity_digest" not in changes:
        bind(report)
    return report


def bind(report, **changes):
    """What the producer records: the identity of exactly what it reviewed."""
    engines = contracts.lane_engines(report["lanes"])
    report["identity_digest"] = None
    if engines is not None and report["policy_digest"]:
        report["identity_digest"] = contracts.job_identity(**{**dict(
            app_id=APP, repository_id=200, pr_number=7, head_sha=report["head_sha"],
            base_sha=report["base_tip_sha"], merge_base_sha=report["base_sha"],
            policy_digest=report["policy_digest"], controller_sha=report["controller_sha"],
            engines=engines, source_manifest_digest=report["source_manifest_digest"]), **changes})[1]
    return report


def receipt_row(report, app=APP, identity=None, **changes):
    return {"id": 1, "name": support.RECEIPT, "app": {"id": app}, "head_sha": HEAD,
            "external_id": identity or BASE + ":" + HEAD, "status": "completed",
            "conclusion": "success", "started_at": support.stamp(NOW),
            "output": engine.check_summary(report, 48000), **changes}


def ci_row(identity=10, app=OTHER_CI, **changes):
    return {"id": identity, "name": "unit tests", "app": {"id": app}, "head_sha": HEAD,
            "status": "completed", "conclusion": "success", "trusted_run": True,
            "check_suite": {"id": 60}, **changes}


def labels(*names, head=HEAD):
    """'builder:x' becomes a declaration for this head; anything else stays as written."""
    return [{"name": name + "@" + head[:12] if re.fullmatch("builder:[a-z]+", name) else name}
            for name in names]


def pull(number=7, head=HEAD, base=BASE, **changes):
    return {"number": number, "state": "open", "draft": False,
            "labels": labels("builder:anthropic", "bug"), "created_at": "2030-01-02T10:00:00Z",
            "base": {"sha": base, "ref": "main"},
            "head": {"sha": head, "ref": "feature", "repo": {"full_name": REPO}}, **changes}


def evaluate(rules=None, receipts=None, ci=None, pr=None, merge_base=BASE, base=BASE, **changes):
    rules = rules or policy()
    return gate.evaluate(
        pr=pr or pull(), base=base, merge_base=merge_base, rule=rules["repositories"][0],
        rules_digest=contracts.policy_digest(rules, REPO),
        rows_by_name={"unit tests": [ci_row()] if ci is None else ci},
        receipts=[receipt_row(receipt(rules))] if receipts is None else receipts,
        app_id=APP, controller_sha=CONTROLLER, now=NOW,
        **{"definitions_unchanged": True, "base_pinned": {PATH}, "retargeted": False, **changes})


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

        for builder in ("anthropic", "google", "human", "openai", "xiaomi"):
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
                      # 'automation' does not say which provider wrote the change.
                      labels("builder:automation"), labels("builder:openai", "builder:automation"),
                      None, [{"name": None}], ["builder:anthropic"],
                      # Without a head, or for another head, it says nothing about this one.
                      [{"name": "builder:anthropic"}], labels("builder:anthropic", head="c" * 40),
                      [{"name": "builder:anthropic@"}], [{"name": "builder:anthropic@" + HEAD}],
                      [{"name": "builder:anthropic@" + HEAD[:11]}],
                      [{"name": "builder:anthropic@" + HEAD[:12].upper()}],
                      [{"name": "builder:anthropic@" + HEAD[:12] + "\n"}],
                      # One unclear declaration makes the whole set unclear.
                      labels("builder:anthropic") + [{"name": "builder:openai"}]):
            self.check(evaluate(pr=pull(labels=value)), "manual_required",
                       "builder_provider_undeclared")

    def test_declaration_never_carries_over_to_a_push_by_another_builder(self):
        strict = policy(minimum_independent_reviewers=2)
        before = labels("builder:anthropic", head="c" * 40)
        self.check(evaluate(strict, pr=pull(labels=before)), "manual_required",
                   "builder_provider_undeclared")
        # The new builder is declared for this head; the old declaration is ignored.
        result = evaluate(strict, pr=pull(labels=before + labels("builder:openai")))
        self.check(result, "manual_required", "not_enough_independent_reviewers")
        self.assertEqual(result["declared_builders"], ["openai"])
        for head in (None, "", HEAD[:12], 5):
            self.assertIsNone(gate.declared_builders({"labels": labels("builder:anthropic"),
                                                      "head": {"sha": head}}))
        self.assertIsNone(gate.declared_builders({"labels": labels("builder:anthropic")}))

    def test_receipts_from_another_reviewer_contract_are_stale(self):
        for lane, change in (("cloudflare", {"reviewer_provider": "xiaomi",
                                             "reviewer_model": "mimo-v2.6-pro"}),
                             ("cloudflare", {"reviewer_model": "gpt-6.1-terra-mini"}),
                             ("cloudflare", {"reviewer_model": "gpt-6.2-sol"}),
                             ("alibaba", {"reviewer_model": "mimo-v2.6-pro-2026-11-01"})):
            report = receipt()
            report["lanes"][lane].update(change)
            bind(report)
            self.check(evaluate(receipts=[receipt_row(report)]), "stale",
                       "reviewer_contract_changed")
        dated = receipt()
        dated["lanes"]["cloudflare"]["reviewer_model"] = "gpt-6.1-terra-2026-10-01"
        bind(dated)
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

    def test_actions_ci_never_passes_without_a_human(self):
        def actions(*rows, **changes):
            return evaluate(actions_policy(), ci=list(rows or [ci_row(app=CI_APP)]), **changes)

        # Even with every other condition met: the run is not bound to this PR.
        result = actions()
        self.check(result, "manual_required", BINDING)
        self.assertEqual(result["reasons"], [BINDING])
        for value in (False, None, "true", 1):
            self.check(actions(ci_row(app=CI_APP, trusted_run=value)), "manual_required",
                       "ci_provenance_unverified", BINDING)
        row = ci_row(app=CI_APP)
        del row["trusted_run"]
        self.check(actions(row), "manual_required", "ci_provenance_unverified")
        # One genuine job never vouches for another Check of the same name.
        self.check(actions(ci_row(app=CI_APP), ci_row(11, app=CI_APP, trusted_run=False)),
                   "manual_required", "ci_provenance_unverified")
        for value in (False, None, 1):
            self.check(actions(definitions_unchanged=value), "manual_required",
                       "ci_definition_changed")
        for value in (set(), {".github/workflows/other.yml"}):
            self.check(actions(base_pinned=value), "manual_required", "ci_base_not_pinned")
        for value in (True, None, 0):
            self.check(actions(retargeted=value), "manual_required",
                       "pull_request_retargeted_or_unknown")
        # One Actions requirement among dedicated ones is enough to need a human.
        mixed = policy(required_checks=[
            {"name": "unit tests", "app_id": OTHER_CI, "workflow_path": None, "commit_attestation": True},
            {"name": "lint", "app_id": CI_APP, "workflow_path": PATH, "commit_attestation": False}])
        self.check(evaluate(mixed), "pending", BINDING)

    def test_dedicated_app_is_its_own_attester(self):
        row = ci_row()
        del row["trusted_run"]
        self.check(evaluate(ci=[row], definitions_unchanged=False, base_pinned=set(),
                            retargeted=True), "pass")
        # Undeclared, its success may belong to another PR or base on the same commit.
        for value in (False, None, 1):
            unbound = policy()
            unbound["repositories"][0]["required_checks"][0]["commit_attestation"] = value
            self.check(evaluate(unbound), "manual_required", BINDING)
        # One undeclared requirement among declared ones is enough to need a human.
        both = policy(required_checks=[
            {"name": "unit tests", "app_id": OTHER_CI, "workflow_path": None, "commit_attestation": True},
            {"name": "lint", "app_id": OTHER_CI, "workflow_path": None, "commit_attestation": False}])
        self.check(evaluate(both), "pending", BINDING)
        # The App that publishes the reviews is not a separate CI.
        own = policy(required_checks=[{"name": "unit tests", "app_id": APP, "workflow_path": None, "commit_attestation": True}])
        self.check(evaluate(own, ci=[ci_row(app=APP)]), "manual_required", "ci_is_this_app")

    def test_receipt_check_must_agree_with_its_own_body(self):
        for conclusion in ("failure", "action_required", "neutral", "cancelled", None):
            self.check(evaluate(receipts=[receipt_row(receipt(), conclusion=conclusion)]), "error",
                       "receipt_conclusion_mismatch")
        report = receipt()
        report["lanes"]["alibaba"]["finding_count"] = 1
        for conclusion in ("success", "failure", "neutral"):
            self.check(evaluate(receipts=[receipt_row(report, conclusion=conclusion)]), "error",
                       "receipt_conclusion_mismatch")

    def test_receipt_proves_only_the_identity_its_producer_recorded(self):
        for change in ({"pr_number": 8}, {"app_id": APP + 1}, {"repository_id": 201}):
            self.check(evaluate(receipts=[receipt_row(bind(receipt(), **change))]), "stale",
                       "identity_mismatch")
        # An older receipt for the same base and head never transfers to a later PR.
        self.check(evaluate(pr=pull(8)), "stale", "identity_mismatch")
        for value in (None, 5, [], {}):
            self.check(evaluate(receipts=[receipt_row(receipt(identity_digest=value))]), "error",
                       "identity_not_recorded")
        report = receipt()
        del report["identity_digest"]
        self.check(evaluate(receipts=[receipt_row(report)]), "error", "identity_not_recorded")
        for value in ("", "sha256:" + "0" * 64):
            self.check(evaluate(receipts=[receipt_row(receipt(identity_digest=value))]), "stale",
                       "identity_mismatch")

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
        self.check(evaluate(receipts=[receipt_row(report, conclusion="action_required")]),
                   "findings", "findings_unresolved")
        report = receipt()
        report["lanes"]["cloudflare"]["gap_count"] = 1
        self.check(evaluate(receipts=[receipt_row(report, conclusion="action_required")]),
                   "manual_required")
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
        other = policy(required_checks=[
            {"name": name, "app_id": OTHER_CI, "workflow_path": None, "commit_attestation": True} for name in ("unit tests", "lint")])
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
        # Nothing this gate publishes can satisfy a required Check, so no earlier decision
        # can outlive its evidence as a success.
        for _status, conclusion in contracts.CHECK_STATES.values():
            self.assertNotIn(conclusion, ("success", "neutral", "skipped"))


class ContractCases(unittest.TestCase):
    def test_policy_rejects_ambiguity(self):
        for change in ({"full_name": "someone/else"}, {"repository_id": True},
                       {"minimum_reviewer_providers": 0}, {"minimum_independent_reviewers": 3},
                       {"builder_provider": "anthropic"},
                       *({"required_checks": value} for value in (
                           *([{"name": name, "app_id": 1, "workflow_path": None, "commit_attestation": True}] for name in (
                               contracts.GATE, support.RECEIPT, support.LEDGER, "dual-review-run")),
                           [{"name": "a", "app_id": 1, "workflow_path": None, "commit_attestation": True}] * 2,
                           [{"name": "a", "app_id": 1}],
                           [{"name": "a", "app_id": 1, "workflow_path": None}],
                           *([{"name": "a", "app_id": 1, "workflow_path": None,
                               "commit_attestation": value}] for value in (None, 1, 0, "true")),
                           [{"name": "a", "app_id": CI_APP, "workflow_path": PATH,
                             "commit_attestation": True}],
                           [{"name": "a", "app_id": 1, "workflow_path": PATH, "commit_attestation": True}],
                           [{"name": "a", "app_id": CI_APP, "workflow_path": None, "commit_attestation": False}],
                           *([{"name": "a", "app_id": CI_APP, "workflow_path": path, "commit_attestation": False}] for path in (
                               "tests.yml", "/" + PATH, PATH + "/x", ".github/workflows/../x.yml",
                               ".github/workflows/a.txt", PATH + "\n", ".github/workflows/.yml", 5)))),
                       {"accepted_controller_revisions": ["main"]}, {"extra": 1}):
            with self.assertRaises(contracts.ContractError):
                policy(**change)
        with self.assertRaises(contracts.ContractError):
            contracts.validate_policy({"schema_version": 1, "gate_mode": "enforce",
                                       "repositories": []})

    def test_workflow_is_pinned_only_in_the_plain_literal_form(self):
        pinned = contracts.pinned_to_base
        line, types = "    branches: [main]\n", "    types: [opened, synchronize, reopened]\n"
        for text in (PINNED, PINNED.replace("\n", "\r\n"), PINNED.replace(types, ""),
                     PINNED.replace(types, "    types: [synchronize, opened]\n"),
                     PINNED.replace("  pull_request:", "  workflow_dispatch:\n  pull_request:"),
                     PINNED.replace(line, "    # note\n" + line)):
            self.assertTrue(pinned(text, "main"), text)
        real = (Path(__file__).resolve().parents[1] / ".github/workflows/hub-offline.yml")
        self.assertTrue(pinned(real.read_text(encoding="utf-8"), "main"))
        changes = (
            (line, ""), (line, "    branches: [release]\n"), (line, "    branches: [main, release]\n"),
            (line, "    branches: ['main']\n"), (line, "    branches: [ma*]\n"), (line, line + line),
            (line, "    branches:\n      - main\n"), (line, "    branches-ignore: [release]\n"),
            (line, line + "    paths: [src]\n"), (line, line + "    paths-ignore: [docs]\n"),
            (line, line + "    paths:\n      - src\n"), (line, line + "    unknown: x\n"),
            (line, line + "    branches-ignore: [x]\n"), (line, "   branches: [main]\n"),
            (line, "      branches: [main]\n"), (line, "    branches: [main] # x\n"),
            (types, "    types: [opened]\n"), (types, "    types: [synchronize]\n"),
            (types, "    types: [labeled]\n"), (types, types + types), (types, "    types: opened\n"),
            ("  pull_request:\n", "  pull_request_target:\n"),
            ("  pull_request:\n", "  pull_request:\n  pull_request:\n"),
            ("  pull_request:\n", "  'pull_request':\n"), ("  pull_request:\n", "  pull_request: &a\n"),
            ("  pull_request:\n", "   pull_request:\n"), ("on:\n", "on: pull_request\n"),
            ("on:\n", "'on':\n"), ("on:\n", "on: \n"), ("on:\n", "on: {}\n"),
            ("on:\n", "true:\n"), ("on:\n", "on:\non:\n"), ("name: Tests\n", "name: Tests\n---\n"),
            ("name: Tests\n", '"on":\n  pull_request:\nname: Tests\n'),
            ("name: Tests\n", "true: [pull_request]\nname: Tests\n"),
            ("name: Tests\n", "? on\n: pull_request\nname: Tests\n"),
            ("permissions:\n", "on:\n  pull_request:\npermissions:\n"),
            ("    types", "\ttypes"), ("  pull_request:\n", "  <<: x\n  pull_request:\n"))
        for old, new in changes:
            text = PINNED.replace(old, new, 1)
            self.assertNotEqual(text, PINNED)
            self.assertFalse(pinned(text, "main"), text)
        # Another event's filter is not the pull_request filter.
        for event in ("push", "workflow_dispatch"):
            text = PINNED.replace(line, "").replace(types, types + f"  {event}:\n" + line)
            self.assertFalse(pinned(text, "main"), text)
        self.assertTrue(pinned(PINNED.replace(types, types + "  push:\n" + line), "main"))
        for text in ("", None, b"x", PINNED.replace("\n", "\r")):
            self.assertFalse(pinned(text, "main"))
        for branch in ("trunk", "ma*", "", "main]", "main\n", "[main"):
            self.assertFalse(pinned(PINNED, branch))

    def test_identity_and_manifest_are_deterministic_and_sensitive(self):
        values = dict(app_id=1, repository_id=2, pr_number=3, head_sha=HEAD,
                      base_sha=BASE, merge_base_sha=BASE, policy_digest="sha256:" + "1" * 64,
                      controller_sha=CONTROLLER, engines={"bug": "a", "security": "b"},
                      source_manifest_digest="sha256:" + "2" * 64)
        first = contracts.job_identity(**values)[1]
        self.assertEqual(first, contracts.job_identity(**values)[1])
        for key, value in (("app_id", 9), ("repository_id", 9), ("pr_number", 4), ("head_sha", "c" * 40), ("base_sha", "c" * 40),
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
        row = ci_row()
        del row["trusted_run"]
        self.rows = {support.RECEIPT: [receipt_row(receipt())], "unit tests": [row],
                     contracts.GATE: []}
        self.trees = {BASE: "5" * 40, HEAD: "5" * 40}
        self.runs = {60: [{"id": 70, "path": PATH, "event": "pull_request", "head_sha": HEAD,
                           "status": "completed", "repository": {"id": 200},
                           "head_repository": {"id": 200}, "head_branch": "feature",
                           "created_at": "2030-01-02T10:00:00Z", "pull_requests": [
                               {"number": 7, "base": {"ref": "main"}, "head": {"sha": HEAD}}]}]}
        self.workflow = {"type": "file", "path": PATH, "encoding": "base64",
                         "content": base64.encodebytes(PINNED.encode()).decode()}
        self.events, self.more_events = [{"event": "labeled"}], False
        self.jobs = {70: [{"id": 10, "name": "unit tests", "head_sha": HEAD,
                           "status": "completed", "conclusion": "success"}]}
        self.partial = None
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
        query = parse_qs(parsed.query)
        if suffix == "/contents/" + PATH:
            assert query["ref"] == [self.tip]
            return deepcopy(self.workflow), False
        if re.fullmatch(r"/issues/[0-9]+/events", suffix):
            return deepcopy(self.events), self.more_events
        if suffix.startswith("/git/trees/"):
            tree = self.trees.get(suffix[11:])
            entries = [{"path": "src", "type": "tree", "sha": "6" * 40}]
            if tree:
                entries.append({"path": ".github", "type": "tree", "sha": tree})
            return {"tree": entries, "truncated": self.partial == "tree"}, False
        for pattern, rows, key in (
                (r"/actions/runs", lambda _m: self.runs.get(int(query["check_suite_id"][0]), []),
                 "workflow_runs"),
                (r"/actions/runs/([0-9]+)/jobs", lambda m: self.jobs.get(int(m[1]), []), "jobs")):
            found = re.fullmatch(pattern, suffix)
            if found:
                page = deepcopy(rows(found))
                return {"total_count": len(page) + (self.partial == key), key: page}, False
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
    def run_gate(self, api, pulls=None, rules=None):
        rules = rules or policy()
        return gate.run_repository(
            api, rules["repositories"][0], rules, limits=LIMITS,
            pulls=deepcopy(api.pulls if pulls is None else pulls), default_branch="main",
            app_id=APP, controller_sha=CONTROLLER, now=NOW)

    def actions(self, change):
        """(state, reasons) with the required CI produced by GitHub Actions."""
        api, rules = FakeGitHub(), actions_policy()
        for row in api.rows["unit tests"]:
            row["app"] = {"id": CI_APP}
        api.rows[support.RECEIPT] = [receipt_row(receipt(rules))]
        change(api)
        counts, results = self.run_gate(api, rules=rules)
        return next(iter(counts)), results[0]["reasons"]

    def last(self, api):
        row = api.writes[-1]
        return row["status"], row["conclusion"], json.loads(
            row["output"]["summary"].split("```json\n")[1].rsplit("\n```")[0])

    def test_publishes_once_and_supersedes_a_pass_when_the_base_moves(self):
        api = FakeGitHub()
        self.assertEqual(self.run_gate(api)[0], {"pass": 1})
        self.assertEqual(self.last(api)[:2], ("completed", "action_required"))
        self.assertIn("(shadow)", api.writes[-1]["output"]["title"])
        self.run_gate(api)
        self.assertEqual(len(api.writes), 1)  # Unchanged decision: no new Check.
        api.tip = "c" * 40
        self.assertEqual(self.run_gate(api)[0], {"stale": 1})
        self.assertEqual(self.last(api)[:2], ("completed", "failure"))
        self.assertEqual(len(api.writes), 2)
        self.assertEqual(api.writes[0]["conclusion"], "action_required")  # Append-only history.

    def test_lost_evidence_never_leaves_a_success_behind(self):
        # Each failure stops the gate before it can write a replacement.
        for fail in ("/pulls/7", contracts.GATE.replace("/", "%2F")):
            api = FakeGitHub()
            self.run_gate(api)
            api.fail = fail
            try:
                self.run_gate(api)
            except Exception:
                pass
            self.assertNotIn("success", [row["conclusion"] for row in api.writes])
        # Labels change without changing the head, so branch protection cannot notice.
        api = FakeGitHub()
        self.run_gate(api)
        api.pulls[0]["labels"] = []
        self.assertNotIn("success", [row["conclusion"] for row in api.rows[contracts.GATE]])

    def test_every_published_decision_is_unable_to_satisfy_a_requirement(self):
        for state in contracts.CHECK_STATES:
            api = FakeGitHub()
            gate.publish(api, REPO, {"state": state, "head_sha": HEAD}, app_id=APP, maximum=100,
                         now=NOW)
            self.assertNotIn(api.writes[-1]["conclusion"], ("success", "neutral", "skipped"))

    def test_required_check_is_traced_to_the_exact_workflow_job(self):
        self.assertEqual(self.actions(lambda api: None), ("manual_required", [BINDING]))
        run = {"path": ".github/workflows/other.yml"}, {"event": "push"}, {"event": "workflow_run"}, \
            {"event": "pull_request_target"}, {"head_sha": "c" * 40}, {"status": "in_progress"}, \
            {"repository": {"id": 201}}, {"head_repository": {"id": 201}}, \
            {"head_repository": None}, {"path": None}, {"head_branch": "other"}, \
            {"head_branch": None}, {"created_at": "2030-01-02T09:59:59Z"}
        job = {"id": 11}, {"name": "other"}, {"head_sha": "c" * 40}, {"conclusion": "failure"}, \
            {"status": "in_progress"}
        changes = [lambda api, c=c: api.runs[60][0].update(c) for c in run]
        changes += [lambda api, c=c: api.jobs[70][0].update(c) for c in job]
        # A Check created through the API lands in a genuine suite but is no job of its run.
        changes += [lambda api: api.rows["unit tests"][0].update(id=999),
                    lambda api: api.rows["unit tests"].append(
                        {**api.rows["unit tests"][0], "id": 999}),
                    lambda api: api.rows["unit tests"][0].update(check_suite=None),
                    lambda api: api.rows["unit tests"][0].update(check_suite={"id": 61}),
                    lambda api: api.runs[60].append({**api.runs[60][0], "id": 71}),
                    lambda api: api.jobs[70].clear()]
        for change in changes:
            state, reasons = self.actions(change)
            self.assertEqual(state, "manual_required")
            self.assertIn("ci_provenance_unverified", reasons)

    def test_run_that_github_associates_with_another_pull_request_is_rejected(self):
        own = {"number": 7, "base": {"ref": "main"}, "head": {"sha": HEAD}}
        for rows in ([{**own, "number": 8}], [{**own, "base": {"ref": "release"}}],
                     [{**own, "head": {"sha": "c" * 40}}], [own, {**own, "number": 8}],
                     [{}], [None], [{**own, "base": None}], [{**own, "head": None}], None, {}, "x",
                     *([{**own, side: value}] for side in ("base", "head")
                       for value in ("x", 5, True, ["x"], 1.5))):
            state, reasons = self.actions(
                lambda api, r=rows: api.runs[60][0].update(pull_requests=r))
            self.assertEqual(state, "manual_required")
            self.assertIn("ci_provenance_unverified", reasons)
        # GitHub empties the list later. Neither that nor a match makes the run pass by itself.
        for rows in ([], [own]):
            self.assertEqual(
                self.actions(lambda api, r=rows: api.runs[60][0].update(pull_requests=r)),
                ("manual_required", [BINDING]))

    def test_run_for_another_base_is_reported(self):
        def workflow(text):
            return lambda api: api.workflow.update(
                content=base64.encodebytes(text.encode()).decode())

        for change in (workflow(PINNED.replace("[main]", "[main, release]")),
                       workflow(PINNED.replace("    branches: [main]\n", "")),
                       lambda api: api.workflow.update(type="symlink"),
                       lambda api: api.workflow.update(path="other.yml"),
                       lambda api: api.workflow.update(encoding="none"),
                       lambda api: api.workflow.update(content="%%%"),
                       lambda api: api.workflow.update(content=base64.b64encode(b"\xff").decode()),
                       lambda api: api.workflow.update(content=None)):
            state, reasons = self.actions(change)
            self.assertEqual(state, "manual_required")
            self.assertIn("ci_base_not_pinned", reasons)
        for change in (lambda api: api.events.append({"event": "base_ref_changed"}),
                       lambda api: api.events.append({"event": "automatic_base_change_succeeded"}),
                       lambda api: api.events.append({"event": "base_ref_force_pushed"}),
                       lambda api: setattr(api, "more_events", True),
                       lambda api: api.events.extend([{"event": "labeled"}] * 99)):
            state, reasons = self.actions(change)
            self.assertEqual(state, "manual_required")
            self.assertIn("pull_request_retargeted_or_unknown", reasons)
        self.assertEqual(self.actions(lambda api: setattr(api, "events", [None]))[0], "error")

    def test_partial_listings_prove_nothing(self):
        for partial in ("workflow_runs", "jobs", "tree"):
            self.assertEqual(self.actions(lambda api, p=partial: setattr(api, "partial", p)),
                             ("error", ["evaluation_failed"]))

    def test_any_change_under_dot_github_needs_a_human(self):
        for base, head in (("5" * 40, "7" * 40), (None, "5" * 40), ("5" * 40, None)):
            state, reasons = self.actions(
                lambda api, b=base, h=head: setattr(api, "trees", {BASE: b, HEAD: h}))
            self.assertEqual(state, "manual_required")
            self.assertIn("ci_definition_changed", reasons)

    def test_dedicated_app_needs_no_actions_lookup(self):
        api = FakeGitHub()
        api.fail = "/actions/"
        api.workflow = None  # Never read for a dedicated App.
        self.assertEqual(self.run_gate(api)[0], {"pass": 1})

    def test_unreadable_evidence_replaces_an_earlier_decision(self):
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
        # Two branches at the same commit: only the ref shows that the PR was retargeted.
        for side in ("base", "head"):
            api = FakeGitHub()
            seen = deepcopy(api.pulls)
            api.pulls[0][side]["ref"] = "release"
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
