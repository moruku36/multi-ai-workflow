"""Offline regressions for conditions observed on the real hub repository."""
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import _central_review_hub_engine as engine
import central_one_shot_auth as auth
import central_one_shot_provenance as provenance
import central_review_hub as hub
import review_contracts as contracts
from check_central_review_hub import BASE, ENV, HEAD, NOW, TARGET, Harness, pull, report

REVISION = "9" * 40
# Public half of a throwaway RSA key; the digest is its Node-exported SPKI PEM.
JWK = {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": "k", "e": "AQAB",
       "n": "suKNhAXuLIFkaxw9Vfs2qs8_GfwpkKZ3q30fOWcbkNCMa_dpVSwyZl-WMS4XRkji4LG6UqyoTWcTz9Nw"
            "iuadpBDcjcw4lb3qUsB3WgTSXUMzlBCqvac4x05E33yocUl3uzsKz0GpEvAlmQHUk660T8xMJpL4VeZf"
            "vEzwnKRfGoYD5YWVaYB4rKFmQ6ArRVBZJUd2DpU8f3-2h3Gj3-p3Ya3lTrcYqx_UtiWVxWiw3DlfjYP4"
            "2aQWRcrnXyQjKB3qOp0vRKUrwCl-gVAtQUaAfD8O_RuIizawviUc9LNUlZWXgmy0DEom1D54w397p_7J"
            "_uXlc-7-LNlxaRvNKylHWw"}
PEM_SHA256 = "42892d0140895310a2631cbe51c8eedbb754e2311efa0a98ac6d52ba5eb1f504"


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def claims(instant):
    return {"iss": provenance.ISSUER, "aud": provenance.audience(None),
            "repository": hub.HUB, "repository_id": provenance.REPOSITORY_ID,
            "repository_owner": hub.OWNER, "repository_owner_id": provenance.OWNER_ID,
            "ref": "refs/heads/main", "ref_type": "branch", "sha": REVISION,
            "workflow_ref": provenance.WORKFLOW, "workflow_sha": REVISION,
            "runner_environment": "github-hosted", "sub": provenance.SUBJECT,
            "event_name": "schedule", "run_id": "7", "run_attempt": "1",
            "iat": instant - 1, "nbf": instant - 1, "exp": instant + 300}


class OneShotInputCases(unittest.TestCase):
    """The signed envelope comes from the event file and reaches no logged place."""

    def text(self, event, name="workflow_dispatch"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_bytes(event if isinstance(event, bytes) else json.dumps(event).encode())
            return hub.one_shot_text({"GITHUB_EVENT_NAME": name, "GITHUB_EVENT_PATH": str(path)})

    def test_only_an_explicit_one_shot_dispatch_supplies_the_envelope(self):
        inputs = {"one_shot": "true", "one_shot_envelope": "signed"}
        for flag in ("true", True):
            self.assertEqual(self.text({"inputs": {**inputs, "one_shot": flag}}), "signed")
        for flag in ("false", False, "", None, "True", 1, 1.0, "yes", ["true"]):
            for empty in ("", None):
                self.assertEqual(self.text({"inputs": {
                    "one_shot": flag, "one_shot_envelope": empty}}), "")
            # A signed one-target request never turns into a recurring run.
            for text in ("signed", " ", 0, False, [], {}):
                with self.assertRaises(hub.Blocked):
                    self.text({"inputs": {"one_shot": flag, "one_shot_envelope": text}})
        with self.assertRaises(hub.Blocked):
            self.text({"inputs": {"one_shot_envelope": "signed"}})
        self.assertEqual(self.text({"inputs": {"one_shot": "false"}}), "")
        for event in ({}, {"inputs": None}, {"inputs": []}, {"inputs": {}}):
            self.assertEqual(self.text(event), "")
        for name in ("schedule", "push", "", "workflow_run"):
            self.assertEqual(self.text({"inputs": inputs}, name), "")

    def test_requested_one_shot_without_a_usable_envelope_stops(self):
        for value in ("", None, 5, ["signed"], {}):
            with self.assertRaises(hub.Blocked):
                self.text({"inputs": {"one_shot": True, "one_shot_envelope": value}})
        valid = json.dumps({"inputs": {"one_shot": True, "one_shot_envelope": "signed"}}).encode()
        self.assertEqual(self.text(valid.ljust(262144)), "signed")
        for raw in (b"", b"not json", b'{"inputs":{},"inputs":{}}', valid.ljust(262145), b"[]"):
            with self.assertRaises(Exception):
                self.text(raw)

    def test_environment_never_supplies_the_envelope(self):
        with patch.dict(hub.os.environ, {"CENTRAL_ONE_SHOT_ENVELOPE": "signed",
                                         "GITHUB_EVENT_NAME": "schedule"}, clear=True), \
                patch.object(hub, "load_config", side_effect=AssertionError("config")), \
                patch("builtins.print") as printed:
            self.assertEqual(hub.main(), 0)
        self.assertEqual(json.loads(printed.call_args.args[0])["status"], "DISABLED")

    def test_forgotten_flag_stops_even_when_recurring_reviews_are_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_text(json.dumps({"inputs": {"one_shot": "false",
                                                   "one_shot_envelope": "signed"}}))
            with patch.dict(hub.os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch",
                                             "GITHUB_EVENT_PATH": str(path),
                                             "CENTRAL_REVIEW_ENABLED": "true"}, clear=True), \
                    patch.object(hub, "load_config", side_effect=AssertionError("config")), \
                    patch.object(hub, "Hub", side_effect=AssertionError("hub")), \
                    patch("builtins.print") as printed:
                self.assertEqual(hub.main(), 1)
        result = json.loads(printed.call_args.args[0])
        self.assertEqual((result["status"], result["reservations"]), ("BLOCKED_OR_UNKNOWN", 0))

    def test_main_uses_exactly_the_dispatched_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_text(json.dumps({"inputs": {"one_shot": "true",
                                                   "one_shot_envelope": "signed"}}))
            with patch.dict(hub.os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch",
                                             "GITHUB_EVENT_PATH": str(path)}, clear=True), \
                    patch.object(hub, "load_config", return_value={"enabled": False, "limits": {
                        "run_timeout_seconds": 1}}), \
                    patch.object(hub, "load_policy", return_value=None), \
                    patch.object(hub, "GitHub"), patch.object(hub, "Hub") as made, \
                    patch("builtins.print"):
                made.return_value.run_one_shot.return_value = {"status": "COMPLETE"}
                self.assertEqual(hub.main(), 0)
        made.return_value.run_one_shot.assert_called_once_with(b"signed")
        made.return_value.run.assert_not_called()

    def test_workflow_never_expands_the_envelope(self):
        text = (Path(__file__).resolve().parents[1]
                / ".github/workflows/central-review-hub.yml").read_text(encoding="utf-8")
        self.assertNotIn("inputs.one_shot_envelope", text)
        self.assertNotIn("CENTRAL_ONE_SHOT_ENVELOPE", text)
        self.assertIn("(github.event_name == 'workflow_dispatch' && inputs.one_shot))", text)
        self.assertNotIn("toJSON(", text)


class ProvenanceCases(unittest.TestCase):
    def test_jwk_without_certificate_encodes_the_exact_public_key(self):
        pem = provenance.public_key_pem(JWK)
        self.assertEqual(hashlib.sha256(pem).hexdigest(), PEM_SHA256)
        for change in ({"e": "Aw"}, {"kty": "EC"}, {"alg": "RS512"}, {"use": "enc"},
                       {"n": JWK["n"][:100]}, {"n": JWK["n"] + "="}, {"n": None}):
            with self.assertRaises(auth.Blocked):
                provenance.public_key_pem({**JWK, **change})

    def test_only_the_immutable_subject_and_ids_are_accepted(self):
        instant = int(NOW.timestamp())

        def check(values):
            provenance.validate_claims(values, revision=REVISION, now=NOW, one_shot=False,
                                       expected_audience=provenance.audience(None))

        check(claims(instant))
        for change in ({"sub": "repo:" + hub.HUB + ":ref:refs/heads/main"},
                       {"sub": provenance.SUBJECT.replace(provenance.REPOSITORY_ID, "1")},
                       {"repository_id": "1"}, {"repository_owner_id": "1"},
                       {"repository_id": int(provenance.REPOSITORY_ID)}):
            with self.assertRaises(auth.Blocked):
                check({**claims(instant), **change})

    def test_launcher_verifies_a_real_signature_from_a_key_without_x5c(self):
        deadline = time.monotonic() + 30
        auth.openssl3(deadline)  # Missing OpenSSL 3 is a failure, never a silent skip.
        with tempfile.TemporaryDirectory(prefix="central-test-launcher-") as directory:
            scratch = Path(directory).resolve()

            def openssl(*argv, maximum=8192):
                return auth.bounded_command([auth.OPENSSL, *argv], cwd=scratch,
                                            deadline=deadline, maximum=maximum)

            openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                    "-out", "key.pem")
            spki = openssl("pkey", "-in", "key.pem", "-pubout", "-outform", "DER")
            modulus = spki[33:33 + 256]  # Fixed 2048-bit SPKI layout.
            jwk = {**JWK, "n": b64url(modulus)}
            values = claims(int(datetime.now(timezone.utc).timestamp()))
            head = b64url(json.dumps({"alg": "RS256", "kid": "k", "typ": "JWT"}).encode())
            signed = head + "." + b64url(json.dumps(values).encode())
            (scratch / "signed").write_bytes(signed.encode())
            openssl("dgst", "-sha256", "-sign", "key.pem", "-out", "sig", "signed")
            token = signed + "." + b64url((scratch / "sig").read_bytes())
            env = {"ACTIONS_ID_TOKEN_REQUEST_URL":
                   "https://run.actions.githubusercontent.com/token?v=1",
                   "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "capability",
                   "GITHUB_REPOSITORY": hub.HUB, "GITHUB_REF": "refs/heads/main",
                   "GITHUB_SHA": REVISION, "GITHUB_WORKFLOW_REF": provenance.WORKFLOW,
                   "GITHUB_WORKFLOW_SHA": REVISION, "GITHUB_EVENT_NAME": "schedule",
                   "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1"}

            def verify(value):
                with patch.dict(provenance.os.environ, env, clear=True), patch.object(
                        provenance, "get_json", side_effect=[{"value": value}, {"keys": [jwk]}]):
                    return provenance.verify_launcher(revision=REVISION, envelope=None,
                                                      deadline=deadline)

            self.assertEqual(verify(token), values)
            forged = {**values, "run_id": "8"}
            with self.assertRaises(auth.Blocked):
                verify(head + "." + b64url(json.dumps(forged).encode()) + "."
                       + token.rsplit(".", 1)[1])


class HubLivenessCases(unittest.TestCase):
    def test_shipping_launcher_runs_the_qualified_engine(self):
        self.assertIs(hub.Hub, engine.Hub)
        self.assertIs(hub.GitHub, engine.GitHub)
        config = hub.load_config()
        self.assertLessEqual(config["limits"]["reservations_per_utc_day"], 6)
        self.assertIn(hub.load_policy()["gate_mode"], ("off", "shadow"))

    def test_recurring_discovery_ignores_activity_on_pre_activation_pr(self):
        h = Harness(self)
        h.memory.pulls[TARGET] = [pull(1, "1" * 40, created_at=ENV["CENTRAL_REVIEW_SINCE"]), pull(2)]
        result = h.controller().run(ENV)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["reservations"], 1)
        h.sources.assert_called_once_with(TARGET, BASE, HEAD)

    def test_pull_request_behind_its_base_does_not_block_the_others(self):
        h = Harness(self)
        behind = pull(1, "1" * 40)
        behind["base"]["sha"] = "0" * 40  # GitHub keeps the old recorded base.
        h.memory.pulls[TARGET] = [behind, pull(2, updated="2030-01-02T02:00:00Z")]
        result = h.controller().run(ENV)
        self.assertEqual(result, {"status": "COMPLETE", "reservations": 1, "completed": 1,
                                  "failed_or_unknown": 0, "deferred": 1})
        h.sources.assert_called_once_with(TARGET, BASE, HEAD)
        self.assertEqual(len(h.ledger()), 1)

    def test_head_moved_between_lanes_finalizes_stale_and_continues(self):
        h = Harness(self)
        other = "c" * 40
        h.memory.pulls[TARGET] = [pull(1), pull(2, other, updated="2030-01-02T02:00:00Z")]

        def moved(lane, binary, diff, snapshots):
            outcome = h.lane(lane, binary, diff, snapshots)
            h.memory.pulls[TARGET][0]["head"]["sha"] = "d" * 40
            return outcome

        h.lanes.side_effect = moved
        result = h.controller().run(ENV)
        first, second = h.receipts()
        self.assertEqual((first["status"], first["conclusion"]), ("completed", "failure"))
        saved = report(first)
        self.assertEqual(saved["status"], "STALE_OR_UNVERIFIABLE")
        self.assertEqual(saved["lanes"]["alibaba"]["status"], "completed")
        self.assertEqual(saved["lanes"]["cloudflare"]["status"], "NOT_STARTED")
        self.assertEqual(report(second)["status"], "BOTH_RECORDED_NOT_ACCEPTED")
        self.assertEqual([c.args[0] for c in h.lanes.call_args_list],
                         ["alibaba", "alibaba", "cloudflare"])
        self.assertEqual((result["reservations"], result["completed"],
                          result["failed_or_unknown"]), (2, 1, 1))
        self.assertFalse(h.memory.unread_writes)

    def test_unreadable_current_state_still_stops_the_whole_run(self):
        h = Harness(self)
        h.memory.pulls[TARGET] = [pull(1), pull(2, "c" * 40)]

        def api(method, path, payload=None):
            if path.endswith("/branches/trunk"):
                raise OSError("offline")
            return h.memory(method, path, payload)

        h.api.side_effect = api
        result = h.controller().run(ENV)
        self.assertEqual(result["status"], "BLOCKED_OR_UNKNOWN")
        self.assertEqual(h.ledger(), [])
        h.lanes.assert_not_called()

    def test_second_target_is_not_reserved_without_time_to_finish_it(self):
        h = Harness(self)
        h.memory.pulls[TARGET] = [pull(1), pull(2, "c" * 40, updated="2030-01-02T02:00:00Z")]
        controller = h.controller()
        controller.deadline = time.monotonic() + controller.target_seconds() - 1
        result = controller.run(ENV)
        self.assertEqual((result["status"], result["reservations"]), ("COMPLETE", 1))
        self.assertEqual(len(h.ledger()), 1)
        self.assertEqual(h.controller().run(ENV)["reservations"], 1)  # Next poll.

    def test_receipt_binds_controller_policy_and_source_manifest(self):
        h = Harness(self)
        controller = h.controller()
        controller.revision = REVISION
        controller.policy = {"schema_version": 1, "gate_mode": "shadow", "repositories": [{
            "full_name": TARGET, "repository_id": 1, "minimum_reviewer_providers": 2,
            "minimum_independent_reviewers": 1, "required_checks": [],
            "accepted_controller_revisions": []}]}
        controller.run(ENV)
        saved = report(h.receipts()[0])
        self.assertEqual(saved["controller_sha"], REVISION)
        for key in ("policy_digest", "source_manifest_digest"):
            self.assertRegex(saved[key], r"\Asha256:[0-9a-f]{64}\Z")

    def identified(self, lane_changes=None, **attributes):
        h = Harness(self)
        controller = h.controller()
        controller.revision, controller.app_id = REVISION, 100
        controller.policy = {"schema_version": 1, "gate_mode": "shadow", "repositories": [{
            "full_name": TARGET, "repository_id": 1, "minimum_reviewer_providers": 2,
            "minimum_independent_reviewers": 1, "required_checks": [],
            "accepted_controller_revisions": []}]}
        for key, value in attributes.items():
            setattr(controller, key, value)

        def lane(name, *_args, **_kwargs):
            record = {"status": "completed", "finding_count": 0, "gap_count": 0, **(
                {"reviewer_provider": "xiaomi", "reviewer_model": "mimo-v2.6-pro",
                 "binary_sha256": "1" * 64} if name == "alibaba" else
                {"reviewer_provider": "openai", "reviewer_model": "gpt-6.1-terra",
                 "skill_revision": "2" * 40})}
            return {**record, **(lane_changes or {})}

        h.lanes.side_effect = lane
        return h, controller

    def test_receipt_records_the_identity_it_actually_reviewed(self):
        h, controller = self.identified()
        # Observed from GitHub, not taken from the policy (which says 1).
        repository_id = h.memory.repositories[0]["id"] = 4242
        self.assertEqual(controller.run(ENV)["completed"], 1)
        saved = report(h.receipts()[0])
        _identity, digest = contracts.job_identity(
            app_id=100, repository_id=repository_id, pr_number=pull()["number"],
            head_sha=HEAD, base_sha=BASE, merge_base_sha=saved["base_sha"],
            policy_digest=saved["policy_digest"], controller_sha=REVISION,
            engines=contracts.lane_engines(saved["lanes"]),
            source_manifest_digest=saved["source_manifest_digest"])
        self.assertEqual(saved["identity_digest"], digest)
        # The public receipt carries the digest only, not the account's numbers.
        self.assertNotIn("identity", saved)
        self.assertNotIn("installation", json.dumps(saved))
        self.assertNotIn("4242", json.dumps(saved))

    def test_identity_is_absent_rather_than_guessed(self):
        for lanes, attributes in ((None, {"policy": None}), (None, {"app_id": None}),
                                  ({"binary_sha256": None, "skill_revision": None}, {}),
                                  (None, {"revision": None})):
            h, controller = self.identified(lanes, **attributes)
            controller.run(ENV)
            saved = report(h.receipts()[0])
            self.assertIsNone(saved["identity_digest"])
            self.assertEqual(saved["status"], "BOTH_RECORDED_NOT_ACCEPTED")

    def test_unreadable_or_renamed_repository_leaves_the_identity_out(self):
        for problem in ("unreadable", "renamed"):
            h, controller = self.identified()
            original, state = h.api.side_effect, {"reads": 0}

            def api(method, path, payload=None, original=original, state=state, h=h,
                    problem=problem):
                result = original(method, path, payload)
                if path == "/repos/" + TARGET and h.lanes.call_count == 2:
                    state["reads"] += 1
                    if state["reads"] > 1:  # After the final currency read.
                        if problem == "unreadable":
                            raise OSError("offline")
                        result[0]["full_name"] = TARGET + "-renamed"
                return result

            h.api.side_effect = api
            controller.run(ENV)
            saved = report(h.receipts()[0])
            self.assertEqual(state["reads"], 2)
            self.assertIsNone(saved["identity_digest"])

    def test_app_id_is_numeric_or_absent(self):
        self.assertEqual(hub.app_id({"APP_ID": "100"}), 100)
        for value in ("", "0", "01", "-1", "1.0", "x", "1" * 17, "1\n"):
            self.assertIsNone(hub.app_id({"APP_ID": value}))
        self.assertIsNone(hub.app_id({}))

    def test_no_workflow_or_tool_handles_the_installation_id(self):
        root = Path(__file__).resolve().parents[1]
        for path in sorted((root / ".github/workflows").glob("*.yml")):
            text = path.read_text(encoding="utf-8").lower()
            for name in ("installation-id", "installation_id", "outputs.app-token", "tojson(steps"):
                self.assertNotIn(name, text, path.name)
        for path in sorted((root / "tools").glob("*.py")):
            self.assertNotIn("INSTALLATION_ID", path.read_text(encoding="utf-8"), path.name)

    def test_every_token_is_requested_only_behind_the_installation_mask(self):
        root = Path(__file__).resolve().parents[1]
        guards = []
        for path in sorted((root / ".github/workflows").glob("*.yml")):
            steps = re.split(r"(?m)^      - ", path.read_text(encoding="utf-8"))
            for before, step in zip(steps, steps[1:]):
                if "create-github-app-token" in step:
                    guards.append(before)
                    self.assertNotRegex(step, r"(?m)^        if:")
        self.assertEqual((len(guards), len(set(guards))), (3, 1))
        guard = guards[0]
        self.assertIn("INSTALLATION_MASK: ${{ secrets.APP_INSTALLATION_MASK }}\n", guard)
        for name in ("if:", "continue-on-error", "shell:"):
            self.assertNotRegex(guard, r"(?m)^        " + name)
        self.assertTrue(guard.startswith("name: Require the installation mask\n"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "runs the step's own script")
    def test_the_installation_mask_step_blocks_without_printing_the_value(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / ".github/workflows/central-review-hub.yml").read_text(encoding="utf-8")
        step = text.split("- name: Require the installation mask\n", 1)[1].split("      - name:", 1)[0]
        script = textwrap.dedent(step.split("        run: |\n", 1)[1])

        def run(**environ):
            done = subprocess.run(["bash", "-e", "-c", script], env=environ, timeout=20,
                                  capture_output=True, text=True)
            for value in environ.values():
                if len(value) > 3:
                    self.assertNotIn(value, done.stdout + done.stderr)
            return done.returncode

        self.assertEqual(run(INSTALLATION_MASK="12345678"), 0)
        self.assertEqual(run(INSTALLATION_MASK="12345678", RUNNER_DEBUG="0"), 0)
        self.assertEqual(run(INSTALLATION_MASK="12345678", RUNNER_DEBUG="1"), 1)
        self.assertEqual(run(), 1)
        for value in ("", "0", "12345", "01234567", "1234567x", "12345678\n9", "1" * 17, " 12345678"):
            self.assertEqual(run(INSTALLATION_MASK=value), 1)


class RestartTraceCases(unittest.TestCase):
    """Compares offline output only; it does not test a live restart."""

    # Hashes come from separately frozen synthetic fixtures.
    EXPECTED = {
        "normal": "5b9ac88fca00aca7e7c6e4a5fb445a9c0cacbf26c5ef5672ffac02ace2120b4e",
        "neg": "77ec48020dfd5f0ccb59b83abd2c99dfdc1dcd5dfe8107c77618cc58db1e051e",
    }

    def test_offline_restart_traces_match_the_frozen_digests(self):
        tests = Path(__file__).resolve().parent
        # PYTHONPATH is relative to the explicit working directory below.
        env = {**hub.os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "../tools"}
        output = {}
        for mode in self.EXPECTED:
            command = [sys.executable, "-B", "restart_trace.py"]
            if mode == "neg":
                command.append("neg")
            result = subprocess.run(command, cwd=tests, env=env, check=True, timeout=45,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            output[mode] = result.stdout
        self.assertNotEqual(output["normal"], output["neg"], "normal and neg outputs must differ")
        actual = {mode: hashlib.sha256(raw).hexdigest() for mode, raw in output.items()}
        self.assertEqual(actual, self.EXPECTED)


if __name__ == "__main__":
    unittest.main()
