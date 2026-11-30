"""Offline cases for the unpaid observe/gate passes and the protection audit."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import _central_review_hub_support as support
import central_review_observe as observe
import review_protection_audit as protection
from review_contracts import GATE, OWNER

APP = 77
NOW = support.utc("2030-01-02T12:00:00Z")
SINCE = "2030-01-02T00:00:00Z"
CONFIG = support.load_config()
OFF = {"schema_version": 1, "gate_mode": "off", "repositories": []}


def repository(name, identity, **changes):
    return {"id": identity, "full_name": OWNER + "/" + name, "owner": {"login": OWNER},
            "private": False, "fork": False, "archived": False, "disabled": False,
            "default_branch": "main", **changes}


def pull(number, name, **changes):
    full = OWNER + "/" + name
    return {"number": number, "state": "open", "draft": False,
            "updated_at": "2030-01-02T01:00:00Z",
            "base": {"sha": "a" * 40, "ref": "main", "repo": {"full_name": full}},
            "head": {"sha": "b" * 40, "repo": {"full_name": full, "fork": False}}, **changes}


def enrollment(name, identity):
    return {"full_name": OWNER + "/" + name, "repository_id": identity,
            "minimum_reviewer_providers": 2, "minimum_independent_reviewers": 1,
            "required_checks": [], "accepted_controller_revisions": []}


RULES = [
    {"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": True,
        "required_status_checks": [{"context": "unit tests", "integration_id": APP}]}},
    {"type": "pull_request", "parameters": {
        "required_approving_review_count": 1, "dismiss_stale_reviews_on_push": True,
        "require_last_push_approval": True}},
    {"type": "non_fast_forward"}, {"type": "deletion"},
]


class FakeGitHub:
    def __init__(self, repos, pulls=None, rules=None, fail=()):
        self.repos, self.pulls = repos, pulls or {}
        self.rules, self.fail, self.calls = rules or {}, fail, []

    def __call__(self, method, path, payload=None):
        assert method == "GET", method  # Observe must never write.
        self.calls.append(path)
        route = urlsplit(path).path
        if any(text in route for text in self.fail):
            raise OSError("offline")
        if route == "/installation/repositories":
            return {"total_count": len(self.repos), "repositories": self.repos}, False
        name = "/".join(route.split("/")[2:4])
        if route.endswith("/pulls"):
            return self.pulls.get(name, []), False
        if "/rules/branches/" in route:
            return self.rules.get(name, []), False
        raise AssertionError(path)


def run(api, policy=OFF, since=SINCE):
    return observe.observe(api, CONFIG, policy, app_id=APP, installation_id=100, since=since)


class ObserveCases(unittest.TestCase):
    def test_every_repository_stays_in_the_denominator_without_private_names(self):
        repos = [repository("open", 1), repository("secret-project", 2, private=True),
                 repository("forked", 3, fork=True), repository("old", 4, archived=True),
                 repository("multi-ai-workflow", 5)]
        api = FakeGitHub(repos, {OWNER + "/open": [pull(1, "open")]})
        result = run(api)
        self.assertEqual(result["inventory"]["total"], 5)
        self.assertEqual(result["inventory"]["by_coverage_class"],
                         {"eligible": 1, "manual_required": 2, "excluded": 2, "unverified": 0})
        self.assertFalse(result["inventory"]["all_enforced"])
        self.assertFalse(result["owner_complete"])
        self.assertTrue(result["complete"])
        self.assertNotIn("secret-project", json.dumps(result))
        self.assertFalse(any("secret-project" in call for call in api.calls))
        self.assertEqual([row["full_name"] for row in result["attention"]], [OWNER + "/open"])

    def test_pull_request_reasons_are_all_counted(self):
        fork, release = pull(3, "open"), pull(4, "open")
        fork["head"]["repo"] = {"full_name": "x/open", "fork": True}
        release["base"]["ref"] = "release"
        deleted = pull(5, "open")
        deleted["head"]["repo"] = None
        rows = [pull(1, "open"), pull(2, "open", draft=True), fork, release, deleted,
                pull(6, "open", updated_at=SINCE)]
        api = FakeGitHub([repository("open", 1)], {OWNER + "/open": rows})
        self.assertEqual(run(api)["pull_requests"]["by_reason"], {
            "before_cutoff": 1, "draft": 1, "eligible": 1, "fork_head": 1,
            "head_repository_missing": 1, "non_default_base": 1})
        self.assertEqual(run(api, since=None)["pull_requests"]["by_reason"]["cutoff_unset"], 2)

    def test_unreadable_repository_is_incomplete_not_protected(self):
        repos = [repository("one", 1), repository("two", 2)]
        result = run(FakeGitHub(repos, fail=("/repos/" + OWNER + "/one/",)))
        self.assertFalse(result["complete"])
        self.assertEqual(result["unavailable"], {"protection": 1, "pulls": 1})
        self.assertEqual(result["protection"]["audited"], 1)
        with self.assertRaises(OSError):
            run(FakeGitHub(repos, fail=("/installation/",)))

    def test_full_rules_still_do_not_claim_verified_protection(self):
        name = OWNER + "/one"
        policy = {**OFF, "repositories": [enrollment("one", 1)]}
        result = run(FakeGitHub([repository("one", 1)], rules={name: RULES}), policy)
        self.assertEqual(result["protection"]["rules_complete"], 1)
        self.assertEqual(result["protection"]["bypass_actors"], "unknown")
        self.assertEqual(result["inventory"]["by_enrollment"]["configured"], 1)
        self.assertEqual(result["inventory"]["enforced"], 0)

    def test_recreated_repository_name_is_not_enrolled(self):
        policy = {**OFF, "repositories": [enrollment("one", 999)]}
        result = run(FakeGitHub([repository("one", 1)]), policy)
        self.assertEqual(result["enrolled_missing_from_installation"], 1)
        self.assertEqual(result["inventory"]["by_enrollment"]["degraded"], 1)


class ProtectionCases(unittest.TestCase):
    def test_each_missing_requirement_is_reported(self):
        self.assertEqual(protection.audit(RULES)["missing"], [])
        self.assertEqual(protection.audit([])["missing"],
                         [n for n in protection.REQUIREMENTS if n != "shadow_gate_not_required"])
        self.assertFalse(protection.audit(RULES)["protection_verified"])

    def test_requiring_the_shadow_gate_is_reported_as_a_defect(self):
        for app in (APP, APP + 1, None):
            rules = RULES + [{"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": GATE, "integration_id": app}]}}]
            result = protection.audit(rules)
            self.assertEqual(result["missing"], ["shadow_gate_not_required"])
            self.assertFalse(result["rules_complete"])

    def test_malformed_or_truncated_rules_raise(self):
        for rules in (None, {}, [1], [{"type": 1}], [{"type": "deletion", "parameters": 1}],
                      [{"type": "required_status_checks", "parameters": {}}],
                      [{"type": "deletion"}] * protection.MAX_RULES):
            with self.assertRaises(Exception):
                protection.audit(rules)


class EntryCases(unittest.TestCase):
    def main(self, *argv, **env):
        output = io.StringIO()
        with patch.dict(observe.os.environ, env, clear=True), redirect_stdout(output):
            code = observe.main(list(argv))
        return code, json.loads(output.getvalue())

    def test_disabled_by_default_without_reading_config(self):
        with patch.object(observe, "load_config", side_effect=AssertionError("config")):
            for mode in ("observe", "gate"):
                self.assertEqual(self.main(mode), (0, {"mode": mode, "status": "DISABLED"}))
        self.assertEqual(self.main("other")[0], 1)
        self.assertEqual(self.main()[0], 1)

    def test_provider_key_or_untrusted_ref_blocks_before_any_request(self):
        env = {"CENTRAL_REVIEW_OBSERVE": "true", "GITHUB_REPOSITORY": observe.HUB,
               "GITHUB_REF": "refs/heads/main", "GH_TOKEN": "fixture", "APP_ID": "77",
               "INSTALLATION_ID": "100"}
        with patch.object(observe, "GitHub") as network:
            for change in ({"MIMO_API_KEY": "key"}, {"OPENAI_API_KEY": "key"}, {"GITHUB_REF": "refs/heads/feature"},
                           {"GITHUB_REPOSITORY": "someone/fork"}):
                code, summary = self.main("observe", **{**env, **change})
                self.assertEqual((code, summary["status"]), (1, "BLOCKED_OR_UNKNOWN"))
            network.assert_not_called()

    def test_enabled_observe_prints_only_the_fixed_summary(self):
        env = {"CENTRAL_REVIEW_OBSERVE": "true", "GITHUB_REPOSITORY": observe.HUB,
               "GITHUB_REF": "refs/heads/main", "GH_TOKEN": "fixture", "APP_ID": "77",
               "INSTALLATION_ID": "100"}
        api = FakeGitHub([repository("one", 1)])
        with patch.object(observe, "GitHub", return_value=api):
            code, summary = self.main("observe", **env)
        self.assertEqual((code, summary["status"]), (0, "COMPLETE"))
        self.assertEqual(summary["inventory"]["total"], 1)

    def test_gate_mode_off_reads_and_writes_nothing(self):
        result = observe.gate(FakeGitHub([]), CONFIG, OFF, app_id=APP, installation_id=100,
                              controller_sha="9" * 40, now=NOW)
        self.assertEqual(result["repositories"], 0)
        policy = {"schema_version": 1, "gate_mode": "shadow",
                  "repositories": [enrollment("gone", 9), enrollment("one", 1)]}
        api = FakeGitHub([repository("one", 1)])
        result = observe.gate(api, CONFIG, policy, app_id=APP, installation_id=100,
                              controller_sha="9" * 40, now=NOW)
        self.assertEqual((result["repositories"], result["failed_or_unknown"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
