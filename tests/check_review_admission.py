"""Offline cases for who may spend, on what, how often and for how long."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import automatic_dual_review as auto
import http.client
import ocr_mimo_connection as connection
import review_admission as admission
import review_lane_worker as worker
from check_review_preflight import BASE, HEAD, ready, offline

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-11-30"
LIMIT = admission.MAX_RESERVATIONS_PER_UTC_DAY
NEARLY_FULL = tuple(range(1, LIMIT))
HTTP = http.client.HTTPConnection


def relay_exchange(message, raw=None, **extra):
    """The relay, and the bytes the CLI would receive, or None if it was stopped."""
    raw = raw or json.dumps({"model": connection.MODEL, "choices": [{
        "finish_reason": "tool_calls", "message": message}], **extra}).encode()
    relay = auto.BoundedReviewRelay(live=True, api_key="k")
    request = {"model": connection.MODEL, "messages": [{"role": "user", "content": "x"}]}
    with patch.object(connection.Relay, "_forward", lambda _self, _body: raw):
        try:
            return relay, relay.exchange(json.dumps(request).encode(), "Bearer " + relay.token,
                                         "/v1/chat/completions")
        except connection.ProbeError:
            return relay, None


def spawn_beat(path):
    """A child that writes while it lives; bounded and detached from our output, so a
    failing case can neither leak it nor hang its caller."""
    subprocess.Popen([sys.executable, "-c", "import sys,time\n"
                      "for _ in range(200): open(sys.argv[1],'a').write('x'); time.sleep(.05)",
                      str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def call(name):
    return {"id": "1", "type": "function", "function": {"name": name, "arguments": "{}"}}


class Admission(unittest.TestCase):
    def stopped(self, h, status):
        with self.assertRaises(ValueError):
            auto.run_review(h.event['pull_request'], 'example/repo')
        h.alibaba.assert_not_called()
        h.cloudflare.assert_not_called()
        self.assertEqual(json.loads(h.receipt.read_bytes())["status"], status)

    def test_only_open_same_repository_pull_requests_are_eligible(self):
        changes = (("head", "repo", {"full_name": "stranger/fork", "id": 2}),
                   # A renamed fork may reuse the name, never the immutable ID.
                   ("head", "repo", {"full_name": "example/repo", "id": 2}),
                   ("head", "repo", {"full_name": "example/other", "id": 1}),
                   ("head", "repo", None), ("head", "sha", "f" * 40),
                   ("base", "sha", "f" * 40), ("base", "ref", "dev"))
        for side, key, value in changes:
            with offline() as h:
                ready(h)
                h.pr[side][key] = value
                with self.assertRaises(ValueError):
                    admission.require_eligible(h.pr, "example/repo", BASE, HEAD)
        with offline() as h:
            admission.require_eligible(h.pr, "example/repo", BASE, HEAD)
            for pr in ({**h.pr, "state": "closed"}, None, {}):
                with self.assertRaises(ValueError):
                    admission.require_eligible(pr, "example/repo", BASE, HEAD)

    def test_fork_event_and_rerun_stop_before_any_fetch_or_reservation(self):
        for attempt, fork in (("1", True), ("2", False), ("", False)):
            with offline() as h:
                ready(h)
                if fork:
                    h.event["pull_request"]["head"]["repo"] = {"full_name": "s/fork", "id": 2}
                    auto.Path.read_text.return_value = json.dumps(h.event)
                auto.os.environ["GITHUB_RUN_ATTEMPT"] = attempt
                self.stopped(h, "PREFLIGHT_REJECTED")
                h.git.assert_not_called()
                h.api.assert_not_called()

    def test_moved_or_closed_pull_request_is_not_reserved(self):
        for change in ({"state": "closed"}, {"head": None}, {"base": None}):
            with offline() as h:
                ready(h)
                live = deepcopy(h.pr)
                for key, value in change.items():
                    live[key] = value if value else {**live[key], "sha": "f" * 40}
                h.live[:] = [live]
                self.stopped(h, "PREFLIGHT_REJECTED")
                h.reserve.assert_not_called()

    def test_pull_request_is_read_again_before_each_lane(self):
        moved = lambda pr: {**pr, "head": {**pr["head"], "sha": "f" * 40}}
        # PR reads: before reservation, before each lane, final.
        for keep, statuses in ((1, ("NOT_STARTED", "NOT_STARTED")),
                               (2, ("completed", "NOT_STARTED"))):
            with offline() as h:
                ready(h)
                h.live[:] = [h.pr] * keep + [moved(h.pr)]
                with self.assertRaises(ValueError):
                    auto.run_review(h.event['pull_request'], 'example/repo')
                saved = json.loads(h.receipt.read_bytes())
                self.assertEqual(saved["status"], "STALE")
                self.assertEqual((saved["lanes"]["alibaba"]["status"],
                                  saved["lanes"]["cloudflare"]["status"]), statuses)
                h.cloudflare.assert_not_called()
                self.assertEqual(h.alibaba.call_count, keep - 1)

    def ledger(self, before, mine=None, after=(), suites=5, total=None):
        """Run one claim against a ledger holding the given IDs before it."""
        calls, rows = [], [{"id": i} for i in before]
        name = admission.LEDGER + DAY

        def api(method, path, payload=None):
            calls.append((method, path))
            if method == "POST":
                self.assertEqual(path, "/repos/example/repo/check-runs")
                rows.append({**payload, "id": 50, "app": {"slug": "github-actions"}, **(mine or {})})
                rows.extend({"id": i} for i in after)
                return {"id": 50}
            self.assertIn("/commits/" + admission.LEDGER_COMMIT + "/", path)
            if "/check-suites" in path:
                return {"total_count": suites}
            self.assertIn("check_name=" + name + "&filter=all", path)
            return {"total_count": len(rows) if total is None else total, "check_runs": rows}

        admission.require_daily_budget(api, "example/repo", DAY)
        admission.claim_slot(api, "example/repo", DAY, BASE + ":" + HEAD)
        return calls

    def test_limit_fits_one_complete_listing(self):
        # The ledger helper uses IDs 49 to 51 for this claim and its neighbours.
        self.assertTrue(1 <= LIMIT < 49)

    def test_last_reservation_of_the_day_is_the_limit(self):
        self.ledger([])
        self.ledger(NEARLY_FULL)
        for before in (range(1, LIMIT + 1), range(1, LIMIT + 3)):
            with self.assertRaises(ValueError):
                self.ledger(before)

    def test_concurrent_writers_cannot_both_take_the_last_slot(self):
        # Another writer's entry appeared between the count and ours.
        with self.assertRaises(ValueError):
            self.ledger(NEARLY_FULL, after=[49])
        self.ledger(NEARLY_FULL, after=[51])

    def test_ledger_entry_is_read_back_exactly_from_a_complete_listing(self):
        for change in ({"id": 51}, {"name": "x"}, {"head_sha": HEAD}, {"external_id": "x"},
                       {"app": None}, {"app": {"slug": "other"}}, {"id": None}, {"id": True}):
            with self.assertRaises(ValueError):
                self.ledger([1], mine=change)
        for kwargs in ({"suites": 1000}, {"suites": None}, {"suites": True}, {"total": 250},
                       {"total": 0}, {"before": [1, 1]}):
            with self.assertRaises(ValueError):
                self.ledger(**{"before": [1], **kwargs})

    def test_ledger_commit_matches_the_central_hub_anchor(self):
        config = json.loads((ROOT / "config/central-review-hub.json").read_text())
        self.assertEqual(admission.LEDGER_COMMIT, config["anchor_sha"])

    def test_exhausted_budget_stops_the_controller_before_reserving(self):
        with offline() as h:
            ready(h)
            h.ledger[:] = [{"id": i} for i in range(LIMIT)]
            self.stopped(h, "PREFLIGHT_REJECTED")
            h.reserve.assert_not_called()

    def test_job_must_fit_before_the_next_utc_day(self):
        for minute, second, allowed in ((44, 59, True), (45, 0, False), (59, 59, False)):
            with offline() as h:
                ready(h)
                h.now = datetime(2026, 11, 30, 23, minute, second, tzinfo=timezone.utc)
                if allowed:
                    auto.run_review(h.event['pull_request'], 'example/repo')
                    self.assertEqual(h.ledger[0]["name"], "dual-review-budget-2026-11-30")
                else:
                    self.stopped(h, "PREFLIGHT_REJECTED")
                    h.reserve.assert_not_called()

    def test_lane_never_starts_on_another_utc_day(self):
        with offline() as h:
            ready(h)

            def slow(*_args, **_kwargs):
                h.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
                return {"findings": [], "unresolved": []}
            h.alibaba.side_effect = slow
            with self.assertRaises(ValueError):
                auto.run_review(h.event['pull_request'], 'example/repo')
            h.cloudflare.assert_not_called()
            lanes = json.loads(h.receipt.read_bytes())["lanes"]
            self.assertEqual(lanes["cloudflare"]["status"], "NOT_STARTED")

    def test_check_is_completed_only_by_the_later_publish_step(self):
        with offline() as h:
            ready(h)
            auto.publish()  # Nothing reserved yet.
            auto.run_review(h.event['pull_request'], 'example/repo')
            self.assertEqual(h.patched, [])
            self.assertEqual(json.loads(h.receipt.read_bytes())["status"],
                             "BOTH_RECORDED_NOT_ACCEPTED")
            auto.publish()
            self.assertEqual([row["conclusion"] for row in h.patched], ["success"])

    def test_publish_rechecks_everything_before_a_success(self):
        for change in ("closed", "retargeted", "tip", "unreadable"):
            with offline() as h:
                ready(h)
                auto.run_review(h.event['pull_request'], 'example/repo')
                h.live[:] = [{"closed": {**h.pr, "state": "closed"}, "unreadable": None,
                              "retargeted": {**h.pr, "base": {**h.pr["base"], "ref": "dev"}}
                              }.get(change, h.pr)]
                h.tip = "f" * 40 if change == "tip" else BASE
                with self.assertRaises(ValueError):
                    auto.publish()
                self.assertEqual([(row["conclusion"], row["output"]["title"]) for row in h.patched],
                                 [("failure", "STALE")])

    def test_final_receipt_is_saved_before_the_publish_request(self):
        with offline() as h:
            ready(h)
            order, real = [], auto.save

            def save(path, value):
                order.append((path.name, value.get("status")))
                if path.name == "dual-review-publish.json":
                    raise OSError("interrupted")
                real(path, value)
            with patch.object(auto, "save", save):
                with self.assertRaises(OSError):
                    auto.run_review(h.event['pull_request'], 'example/repo')
            at = [name for name, _status in order].index("dual-review-publish.json")
            self.assertEqual(order[at - 1], ("receipt.json", "BOTH_RECORDED_NOT_ACCEPTED"))
            auto.publish()
            self.assertEqual(h.patched, [])

    def test_interrupted_save_keeps_the_previous_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipt.json"
            auto.save(path, {"a": 1})
            with patch.object(auto.os, "replace", side_effect=OSError("stop")):
                with self.assertRaises(OSError):
                    auto.save(path, {"a": 2})
            self.assertEqual(json.loads(path.read_bytes()), {"a": 1})

    def test_workflow_activation_and_publish_order(self):
        text = (ROOT / ".github/workflows/automatic-dual-review.yml").read_text()
        # Older runs can be rerun with older code; their variable must stay unused.
        self.assertIn("vars.AUTOMATIC_REVIEW_ENABLED }}", text)
        self.assertNotIn("vars.DUAL_REVIEW_ENABLED", text)
        # One checkout, of the workflow's own revision: a PR's base.sha may predate the guards.
        self.assertEqual([line.strip() for line in text.splitlines()
                          if line.strip().startswith("ref:")], ["ref: ${{ github.workflow_sha }}"])
        self.assertEqual(text.count("actions/checkout@"), 1)
        self.assertNotIn("pull_request.base.sha", text)
        self.assertIn("head_sha }}-${{ github.run_attempt }}\n", text)
        upload, publish = text.index("id: receipt"), text.index("automatic_dual_review.py publish")
        self.assertLess(upload, publish)
        self.assertIn("if: always() && steps.receipt.outcome == 'success'", text[upload:publish])
        self.assertIn("if-no-files-found: error", text[upload:publish])
        for name in ("MIMO_API_KEY", "OPENAI_API_KEY"):
            self.assertNotIn("secrets." + name, text[upload:])

    def test_unclaimed_slot_never_spends(self):
        with offline() as h:
            ready(h)
            with patch.object(admission, "claim_slot", side_effect=ValueError("lost")):
                self.stopped(h, "RESERVATION_FAILED_OR_UNKNOWN")

    def test_base_must_be_the_live_tip_of_main(self):
        for tip in ("f" * 40, None):
            with offline() as h:
                ready(h)
                h.tip = tip
                self.stopped(h, "PREFLIGHT_REJECTED")
                h.reserve.assert_not_called()
        for ref in (None, {}, {"ref": "refs/heads/dev", "object": {"sha": BASE}}):
            with self.assertRaises(ValueError):
                admission.require_base_tip(lambda *_a, ref=ref: ref, "example/repo", BASE)

    def test_pull_request_changed_during_the_last_lane_is_never_a_success(self):
        for change in (lambda pr: {**pr, "state": "closed"},
                       lambda pr: {**pr, "base": {**pr["base"], "ref": "dev"}},
                       lambda pr: {**pr, "head": {**pr["head"], "repo": None}}, lambda pr: None):
            with offline() as h:
                ready(h)
                h.live[:] = [h.pr] * 3 + [change(h.pr)]
                with self.assertRaises(ValueError):
                    auto.run_review(h.event['pull_request'], 'example/repo')
                h.cloudflare.assert_called_once()
                self.assertEqual(json.loads(h.receipt.read_bytes())["status"], "STALE")
                self.assertEqual(json.loads(h.outcome.read_bytes())["conclusion"], "failure")

    def test_incomplete_listing_never_proves_the_marker_absent(self):
        for suites, page in ((5, {"total_count": 250, "check_runs": []}), (5, {"check_runs": []}),
                             (5, {"total_count": 0}), (5, []), (5, None),
                             (5, {"total_count": True, "check_runs": [{}]}),
                             (5, {"total_count": 101, "check_runs": [{}] * 101}),
                             (1000, {"total_count": 0, "check_runs": []}),
                             (None, {"total_count": 0, "check_runs": []})):
            replies = [{"total_count": suites}, page]
            with patch.object(auto, "api", side_effect=replies) as api:
                with self.assertRaises(ValueError):
                    auto.reserve("example/repo", BASE, HEAD)
            self.assertNotIn("POST", [c.args[0] for c in api.call_args_list])

    def test_reservation_is_read_back_exactly_before_spending(self):
        good = {"id": 7, "name": "dual-review-receipt", "head_sha": HEAD,
                "external_id": BASE + ":" + HEAD, "status": "in_progress",
                "app": {"slug": "github-actions"}}
        empty = {"total_count": 0, "check_runs": []}
        few = {"total_count": 5}
        with patch.object(auto, "api", side_effect=[few, empty, {"id": 7}, good]):
            self.assertEqual(auto.reserve("example/repo", BASE, HEAD), 7)
        for change in ({"id": 8}, {"name": "x"}, {"head_sha": BASE}, {"external_id": "x"},
                       {"status": "completed"}, {"app": None}, {"app": {"slug": "other"}}):
            with patch.object(auto, "api", side_effect=[few, empty, {"id": 7}, {**good, **change}]):
                with self.assertRaises(ValueError):
                    auto.reserve("example/repo", BASE, HEAD)
        with patch.object(auto, "api", side_effect=[few, empty, {"id": None}]):
            with self.assertRaises(ValueError):
                auto.reserve("example/repo", BASE, HEAD)

    def disturb(self, h, matches, fault):
        """The original fake always acts first, so a faulted POST has still persisted."""
        real, seen = h.api.side_effect, []

        def api(method, path, payload=None):
            reply = real(method, path, payload)
            if not matches(method, path, payload):
                return reply
            seen.append(path)
            return fault(len(seen), reply)
        h.api.side_effect = api

    def reservation_calls(self, h, reads, posts):
        calls = [c.args for c in h.api.call_args_list]
        self.assertEqual([c[1] for c in calls if c[0] == "GET" and "/check-runs/" in c[1]],
                         ["/repos/example/repo/check-runs/7"] * reads)
        self.assertEqual(len([c for c in calls if c[0] == "POST"]), posts)

    def reservation_unknown(self, h, stage, reads, posts):
        with self.assertRaises((TimeoutError, ValueError)):
            auto.run_review(h.event['pull_request'], 'example/repo')
        self.reservation_calls(h, reads, posts)
        h.alibaba.assert_not_called()
        h.cloudflare.assert_not_called()
        self.assertFalse(h.outcome.exists())
        self.assertEqual(h.patched, [])
        text = h.receipt.read_bytes().decode()
        self.assertNotIn("PRIVATE", text)
        saved = json.loads(text)
        self.assertEqual((saved["status"], saved["lanes"], saved.get("reservation_stage")),
                         ("RESERVATION_FAILED_OR_UNKNOWN", {}, stage))

    def test_receipt_readback_timeout_is_read_once_more_then_spends(self):
        def fault(seen, reply):
            if seen == 1:
                raise TimeoutError("PRIVATE_TIMEOUT")
            return reply
        with offline() as h:
            ready(h)
            self.disturb(h, lambda _m, path, _p: path.endswith("/check-runs/7"), fault)
            auto.run_review(h.event['pull_request'], 'example/repo')
            self.reservation_calls(h, reads=2, posts=2)
            h.alibaba.assert_called_once()
            h.cloudflare.assert_called_once()
            self.assertEqual(json.loads(h.receipt.read_bytes())["status"],
                             "BOTH_RECORDED_NOT_ACCEPTED")

    def test_new_receipt_404_then_visible(self):
        real_api, path, events = auto.api, "/repos/example/repo/check-runs/7", []

        def fault(seen, reply):
            events.append(("read", h.alibaba.call_count, h.cloudflare.call_count))
            return real_api("GET", path) if seen == 1 else reply
        with offline() as h:
            ready(h)
            auto.os.environ["GH_TOKEN"] = "PRIVATE_DUMMY_TOKEN"
            self.disturb(h, lambda _m, called, _p: called.endswith("/check-runs/7"), fault)
            with patch.object(auto.http.client, "HTTPSConnection") as https, \
                    patch.object(auto.time, "sleep",
                                 side_effect=lambda seconds: events.append(("sleep", seconds))):
                response = https.return_value.getresponse.return_value
                response.status = 404
                response.read.return_value = b'{"message": "PRIVATE_NOT_FOUND"}'
                auto.run_review(h.event['pull_request'], 'example/repo')
            # The real api() saw the 404; no provider had run by either read.
            https.return_value.request.assert_called_once()
            self.assertEqual(https.return_value.request.call_args.args[:2], ("GET", path))
            self.assertEqual(events, [("read", 0, 0), ("sleep", 1), ("read", 0, 0)])
            self.reservation_calls(h, reads=2, posts=2)
            self.assertEqual([c.args[2]["name"] for c in h.api.call_args_list
                              if c.args[0] == "POST"], [admission.RECEIPT, admission.LEDGER + DAY])
            h.alibaba.assert_called_once()
            h.cloudflare.assert_called_once()
            text = h.receipt.read_bytes().decode()
            self.assertNotIn("PRIVATE", text)
            self.assertEqual(json.loads(text)["status"], "BOTH_RECORDED_NOT_ACCEPTED")

    def test_persistent_receipt_readback_timeout_stops_after_two_reads(self):
        def fault(_seen, _reply):
            raise TimeoutError("PRIVATE_TIMEOUT")
        with offline() as h:
            ready(h)
            self.disturb(h, lambda _m, path, _p: path.endswith("/check-runs/7"), fault)
            self.reservation_unknown(h, "receipt_readback", reads=2, posts=1)
            self.assertEqual(h.ledger, [])
            self.assertEqual(json.loads(h.receipt.read_bytes()).get("receipt_readback"),
                             {"attempts": 2, "first": "timeout", "reason": "timeout"})

    def test_readback_still_404(self):
        def fault(_seen, _reply):
            raise auto.GitHubHTTPError(404)
        with offline() as h, patch.object(auto.time, "sleep") as sleep:
            ready(h)
            self.disturb(h, lambda _m, path, _p: path.endswith("/check-runs/7"), fault)
            self.reservation_unknown(h, "receipt_readback", reads=2, posts=1)
            sleep.assert_called_once_with(1)
            self.assertEqual(h.ledger, [])
            saved = json.loads(h.receipt.read_bytes())
            self.assertEqual(saved.get("receipt_readback"),
                             {"attempts": 2, "first": "http_404", "reason": "http_404"})

    def test_readback_403_stops(self):
        # Only the first read is refused: a retry would wrongly go on to spend.
        def fault(seen, reply):
            if seen == 1:
                raise auto.GitHubHTTPError(403)
            return reply
        with offline() as h, patch.object(auto.time, "sleep") as sleep:
            ready(h)
            self.disturb(h, lambda _m, path, _p: path.endswith("/check-runs/7"), fault)
            self.reservation_unknown(h, "receipt_readback", reads=1, posts=1)
            sleep.assert_not_called()
            self.assertEqual(h.ledger, [])
            saved = json.loads(h.receipt.read_bytes())
            self.assertEqual(saved.get("receipt_readback"),
                             {"attempts": 1, "reason": "http_403"})

    def test_persisted_ledger_post_that_times_out_is_never_replayed(self):
        def fault(_seen, _reply):
            raise TimeoutError("PRIVATE_TIMEOUT")
        with offline() as h:
            ready(h)
            self.disturb(h, lambda method, _path, payload: method == "POST"
                         and payload["name"].startswith(admission.LEDGER), fault)
            self.reservation_unknown(h, "ledger_create", reads=1, posts=2)
            self.assertEqual(len(h.ledger), 1)

    def test_wrong_receipt_identity_is_not_read_again(self):
        # Only the first read is wrong: a retry would wrongly go on to spend.
        def fault(seen, reply):
            return {**reply, "external_id": "PRIVATE_IDENTITY"} if seen == 1 else reply
        with offline() as h:
            ready(h)
            self.disturb(h, lambda _m, path, _p: path.endswith("/check-runs/7"), fault)
            self.reservation_unknown(h, "receipt_readback", reads=1, posts=1)
            self.assertEqual(h.ledger, [])
            self.assertEqual(json.loads(h.receipt.read_bytes()).get("receipt_readback"),
                             {"attempts": 1, "reason": "mismatch"})

    def test_control_paths_are_rejected_anywhere_in_the_tree(self):
        for path in (".opencodereview/rule.json", "a/.OpenCodeReview/x", ".gitattributes",
                     "sub/.gitattributes", "pkg/rule.json", "pkg/CONFIG.JSON", ".github/x.yml",
                     "x/opencodereview.md"):
            with self.assertRaises(ValueError):
                admission.reject_control_paths(["docs/a.md", path])
        admission.reject_control_paths(["docs/a.md", "src/config.py", "a/rules.json"])

    def test_collect_applies_the_control_path_check(self):
        with offline() as h:
            ready(h)
            h.git.side_effect = [b"", b"c" * 40, b"diff", b".opencodereview/rule.json\0"]
            self.stopped(h, "PREFLIGHT_REJECTED")
            h.reserve.assert_not_called()

    def test_only_output_tools_reach_the_cli(self):
        for name in ("task_done", "code_comment"):
            self.assertIsNotNone(relay_exchange({"content": None, "tool_calls": [call(name)]})[1])
        for message in ({"tool_calls": [call("file_read")]},
                        {"tool_calls": [call("task_done"), call("code_search")]},
                        {"tool_calls": [call("Task_Done")]}, {"tool_calls": [call(None)]},
                        {"content": "x", "function_call": {"name": "file_read"}}):
            relay, forwarded = relay_exchange({"content": None, **message})
            self.assertIsNone(forwarded)
            self.assertTrue(relay.halted)
            self.assertEqual((relay.response_reason, relay.completed), ("unexpected_tools", 0))

    def test_cli_receives_only_the_rebuilt_reply(self):
        message = {"content": None, "tool_calls": [{**call("task_done"), "extra": "x",
                                                    "Function": {"name": "file_read"}}],
                   "Tool_Calls": [call("file_read")], "extra": "x"}
        forwarded = relay_exchange(message, extra="file_read")[1]
        self.assertEqual(json.loads(forwarded), {
            "object": "chat.completion", "model": connection.MODEL, "usage": {},
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [call("task_done")]}}]})

    def test_duplicate_or_malformed_fields_are_rejected_not_interpreted(self):
        good = json.dumps([call("task_done")])
        bad = json.dumps([call("file_read")])
        shape = '{"model":"%s","choices":[{"finish_reason":"tool_calls","message":{%%s}}]}' % connection.MODEL
        raws = [shape % ('"tool_calls":%s,"tool_calls":%s' % pair)
                for pair in ((bad, good), (good, bad), (good, good))]
        raws += [shape % ('"tool_calls":' + value) for value in (
            '{"function":"file_read"}', '[{}]', '[null]', '"file_read"', '[[]]',
            good.replace('"id": "1"', '"id": ""'), good.replace('"function", "function"', '"x", "function"'),
            good.replace('"{}"', '{}'))]
        raws += [shape % '"content":[1]', shape % '"content":NaN', "not json", "[]", "null",
                 '{"model":"%s","choices":[]}' % connection.MODEL,
                 (shape % '"content":"x"').replace("]}", ',{"message":{}}]}')]
        for raw in raws:
            relay, forwarded = relay_exchange(None, raw=raw.encode())
            self.assertIsNone(forwarded, raw)
            self.assertTrue(relay.halted)
            self.assertIn(relay.response_reason, ("malformed_response", "unexpected_tools"))

    def test_oversized_reply_is_rejected_before_it_is_rebuilt(self):
        message = {"choices": [{"finish_reason": "stop", "message": {"content": "x"}}]}
        body = json.dumps({"model": connection.MODEL, **message}).encode()
        for size, accepted in ((connection.MAX_RESPONSE_BYTES, True),
                               (connection.MAX_RESPONSE_BYTES + 1, False)):
            forwarded = relay_exchange(None, raw=body.ljust(size))[1]
            self.assertEqual(forwarded is not None, accepted)

    def test_oversized_security_request_is_known_before_reservation(self):
        with offline() as h:
            ready(h)
            with patch.object(auto, "build_guidance_body",
                              return_value=b"x" * (auto.MAX_GUIDANCE_REQUEST_BYTES + 1)):
                self.stopped(h, "PREFLIGHT_REJECTED")
            h.reserve.assert_not_called()
        with patch.object(auto, "read_guidance", return_value=([], "g")):
            auto.require_guidance_fits("+x", {"a.py": ["", "x" * 24000]})
            with self.assertRaises(ValueError):
                auto.require_guidance_fits("\x01" * 24000, {"a.py": ["", "\x01" * 24000]})

    def test_each_lane_gets_a_deadline_inside_the_job_timeout(self):
        with offline() as h:
            ready(h)
            start = time.monotonic()
            auto.run_review(h.event['pull_request'], 'example/repo')
            for lane, seconds in auto.LANE_SECONDS.items():
                self.assertTrue(seconds <= h.ends[lane] - start < seconds + 30)
                deadline = getattr(h, lane).call_args.kwargs["attempt_deadline"]
                self.assertEqual(deadline, h.ends[lane] - auto.LANE_GRACE)
        text = (ROOT
                / ".github/workflows/automatic-dual-review.yml").read_text()
        self.assertIn("timeout-minutes: 10\n", text)
        self.assertLess(sum(auto.LANE_SECONDS.values()), 10 * 60 - 120)
        self.assertGreater(admission.DAY_MARGIN, timedelta(minutes=10))
        self.assertIn("github.event.workflow_run.head_repository.id"
                      " == github.event.repository.id", text)
        self.assertIn("workflow_run:", text)
        self.assertNotIn("pull_request_target:", text)
        self.assertLess(text.index("automatic_dual_review.py verify-signal"),
                        text.index("secrets.MIMO_API_KEY"))


class DeadlineCases(unittest.TestCase):
    """A real loopback socket that always sends the next byte before the socket timeout."""

    def serve(self, prefix):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)

        def drip():
            try:
                conn, _peer = server.accept()
                with conn:
                    conn.recv(65536)
                    conn.sendall(prefix)
                    for _ in range(100):
                        conn.sendall(b"x")
                        time.sleep(0.1)
            except OSError:
                pass

        threading.Thread(target=drip, daemon=True).start()
        port = server.getsockname()[1]
        return patch.object(connection.http.client, "HTTPSConnection",
                            lambda _host, timeout: HTTP("127.0.0.1", port, timeout=timeout))

    def test_trickling_body_or_headers_cannot_outlast_the_deadline(self):
        for prefix in (b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n",
                       b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n",
                       b"HTTP/1.1 200 OK\r\nX-Slow: "):
            for sender in (auto.BoundedGuidanceSender, auto.BoundedReviewRelay):
                with self.serve(prefix):
                    start = time.monotonic()
                    relay = sender(live=True, api_key="k", attempt_deadline=start + 0.5)
                    with self.assertRaises(Exception):
                        relay._forward(b"{}")
                    self.assertLess(time.monotonic() - start, 3)
                self.assertEqual((relay.stop_reason, relay.payload_budget.attempts),
                                 ("deadline", 1))

    def test_nothing_is_sent_when_connecting_outlasts_the_deadline(self):
        sent = []

        class Slow:
            sock = None

            def connect(self):
                time.sleep(0.4)

            def request(self, *args):
                sent.append(args)

            def close(self):
                pass

        with patch.object(connection.http.client, "HTTPSConnection", lambda *_a, **_k: Slow()):
            for sender in (auto.BoundedGuidanceSender, auto.BoundedReviewRelay):
                relay = sender(live=True, api_key="k", attempt_deadline=time.monotonic() + 0.1)
                with self.assertRaises(connection.ProbeError):
                    relay._forward(b"{}")
                self.assertEqual((relay.stop_reason, sent), ("deadline", []))

    def test_the_clock_decides_even_if_the_timer_never_ran(self):
        with patch.object(connection.threading, "Timer"):
            late = connection._Deadline(None, time.monotonic() - 0.001)
            with self.assertRaises(connection.ProbeError):
                late.check()
            self.assertTrue(late.expired)
            connection._Deadline(None, time.monotonic() + 60).check()
            connection._Deadline(None, None).check()

    def test_response_inside_the_deadline_is_returned_whole(self):
        with self.serve(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n"):
            relay = auto.BoundedGuidanceSender(live=True, api_key="k",
                                               attempt_deadline=time.monotonic() + 20)
            self.assertEqual(relay._forward(b"{}"), b"xxx")
        self.assertIsNone(relay.stop_reason)


class WorkerCases(unittest.TestCase):
    """Real forked workers."""

    def failed(self, lane, run, seconds):
        start = time.monotonic()
        with self.assertRaises(auto.LaneError) as caught:
            worker.supervise(lane, run, start + seconds)
        self.assertLess(time.monotonic() - start, seconds + 3)
        return caught.exception

    def test_result_and_lane_diagnostics_cross_the_boundary(self):
        self.assertEqual(worker.supervise("cloudflare", lambda: {"findings": []},
                                          time.monotonic() + 20), {"findings": []})

        def fail():
            raise auto.LaneError("cloudflare", "response_validation")
        self.assertEqual(self.failed("cloudflare", fail, 20).diagnostics["failure_stage"],
                         "response_validation")

        def foreign():
            raise auto.LaneError("alibaba", "response_validation")
        for run in (foreign, lambda: 1 / 0, lambda: os._exit(0), lambda: None, lambda: {"x": object()},
                    lambda: {"x": "y" * (worker.MAX_RESULT_BYTES + 1)}):
            self.assertEqual(self.failed("cloudflare", run, 20).diagnostics["failure_stage"],
                             "lane_worker")

    def test_stuck_lane_and_its_children_die_at_the_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            beat = Path(tmp) / "beat"

            def stuck():
                spawn_beat(beat)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                time.sleep(12)
            self.failed("alibaba", stuck, 5)
            size = beat.stat().st_size
            self.assertGreater(size, 0)
            time.sleep(0.5)
            self.assertEqual(beat.stat().st_size, size)

    def test_children_do_not_outlive_a_finished_lane(self):
        with tempfile.TemporaryDirectory() as tmp:
            beat = Path(tmp) / "beat"

            def leaves_child():
                spawn_beat(beat)
                while not beat.exists():
                    time.sleep(0.05)
                return {"findings": []}
            worker.supervise("alibaba", leaves_child, time.monotonic() + 20)
            size = beat.stat().st_size
            time.sleep(0.5)
            self.assertEqual(beat.stat().st_size, size)

    def test_worker_holds_only_its_own_provider_key(self):
        keys = {"MIMO_API_KEY": "m", "OPENAI_API_KEY": "o", "GH_TOKEN": "g"}
        names = lambda: {"names": sorted(set(keys) & set(os.environ))}
        with patch.dict(os.environ, keys):
            for lane, key in (("alibaba", "MIMO_API_KEY"), ("cloudflare", "OPENAI_API_KEY")):
                self.assertEqual(worker.supervise(lane, names, time.monotonic() + 20),
                                 {"names": [key]})
            self.assertEqual(names()["names"], sorted(keys))

    def test_controller_runs_both_lanes_in_workers(self):
        with offline() as h:
            ready(h)
            h.alibaba.side_effect = lambda *_a, **_k: time.sleep(12)
            h.cloudflare.side_effect = lambda *_a, **_k: {"findings": [], "unresolved": []}
            with patch.object(auto, "supervise", worker.supervise), \
                    patch.dict(auto.LANE_SECONDS, {"alibaba": 1}):
                with self.assertRaises(ValueError):
                    auto.run_review(h.event['pull_request'], 'example/repo')
            lanes = json.loads(h.receipt.read_bytes())["lanes"]
            self.assertEqual((lanes["alibaba"]["status"], lanes["cloudflare"]["status"]),
                             ("FAILED_OR_UNKNOWN", "completed"))
            self.assertEqual(lanes["alibaba"]["diagnostics"]["failure_stage"], "lane_worker")


if __name__ == "__main__":
    unittest.main()
