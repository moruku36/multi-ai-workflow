"""Offline cases for who may spend, on what, how often and for how long."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import automatic_dual_review as auto
import http.client
import ocr_mimo_connection as connection
import review_admission as admission
from check_review_preflight import BASE, HEAD, ready, offline

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
HTTP = http.client.HTTPConnection


def relay_exchange(message, **kwargs):
    raw = json.dumps({"model": connection.MODEL, "choices": [{
        "finish_reason": "tool_calls", "message": message}]}).encode()
    relay = auto.BoundedReviewRelay(live=True, api_key="k", **kwargs)
    request = {"model": connection.MODEL, "messages": [{"role": "user", "content": "x"}]}
    with patch.object(connection.Relay, "_forward", lambda _self, _body: raw):
        try:
            relay.exchange(json.dumps(request).encode(), "Bearer " + relay.token,
                           "/v1/chat/completions")
        except connection.ProbeError:
            return relay, False
    return relay, True


def call(name):
    return {"id": "1", "type": "function", "function": {"name": name, "arguments": "{}"}}


class Admission(unittest.TestCase):
    def stopped(self, h, status):
        with self.assertRaises(ValueError):
            auto.main()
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
        # Reads: before reservation, before each lane, final.
        for keep, statuses in ((1, ("NOT_STARTED", "NOT_STARTED")),
                               (2, ("completed", "NOT_STARTED"))):
            with offline() as h:
                ready(h)
                h.live[:] = [h.pr] * keep + [moved(h.pr)]
                with self.assertRaises(ValueError):
                    auto.main()
                saved = json.loads(h.receipt.read_bytes())
                self.assertEqual(saved["status"], "STALE")
                self.assertEqual((saved["lanes"]["alibaba"]["status"],
                                  saved["lanes"]["cloudflare"]["status"]), statuses)
                h.cloudflare.assert_not_called()
                self.assertEqual(h.alibaba.call_count, keep - 1)

    def test_daily_budget_counts_todays_reservations_across_heads(self):
        def check(used_today, runs=3, **changes):
            def api(_method, path, _payload=None):
                if "/actions/" in path:
                    self.assertIn("created=%3E%3D2026-11-29&", path)
                    rows = [{"head_sha": str(i) * 40, "conclusion": "failure"}
                            for i in range(runs)]
                    # Skipped fork runs are never looked up and cannot use the budget.
                    rows.append({"head_sha": "not-a-sha", "conclusion": "skipped"})
                    return {"total_count": len(rows), "workflow_runs": rows, **changes}
                mine = used_today if "/" + "0" * 40 + "/" in path else 0
                rows = [{"started_at": "2026-11-30T00:00:00Z"}] * mine + [
                    {"started_at": "2026-11-29T23:59:59Z"}]
                return {"total_count": len(rows), "check_runs": rows}
            admission.require_daily_budget(api, "example/repo", NOW)

        check(admission.MAX_RESERVATIONS_PER_UTC_DAY - 1)
        for kwargs in ({"used_today": 6}, {"used_today": 7},
                       {"used_today": 0, "total_count": 101}, {"used_today": 0, "total_count": None},
                       {"used_today": 0, "workflow_runs": None},
                       {"used_today": 0, "workflow_runs": [], "total_count": 1},
                       {"used_today": 0, "total_count": 1,
                        "workflow_runs": [{"head_sha": "x", "conclusion": None}]}):
            with self.assertRaises(ValueError):
                check(**kwargs)

    def test_exhausted_budget_stops_the_controller_before_reserving(self):
        with offline() as h:
            ready(h)
            h.used = admission.MAX_RESERVATIONS_PER_UTC_DAY
            self.stopped(h, "PREFLIGHT_REJECTED")
            h.reserve.assert_not_called()

    def test_budget_rejects_receipts_without_a_usable_time(self):
        for started in (None, "", "yesterday", 5, "2026-11-30T00:00:00+00:00"):
            def api(_method, path, _payload=None, started=started):
                if "/actions/" in path:
                    return {"total_count": 1, "workflow_runs": [
                        {"head_sha": "0" * 40, "conclusion": None}]}
                return {"total_count": 1, "check_runs": [{"started_at": started}]}
            with self.assertRaises(ValueError):
                admission.require_daily_budget(api, "example/repo", NOW)

    def test_incomplete_listing_never_proves_the_marker_absent(self):
        for page in ({"total_count": 250, "check_runs": []}, {"check_runs": []},
                     {"total_count": 0}, [], None, {"total_count": True, "check_runs": [{}]},
                     {"total_count": 101, "check_runs": [{}] * 101}):
            with patch.object(auto, "api", side_effect=[page, AssertionError("posted")]):
                with self.assertRaises(ValueError):
                    auto.reserve("example/repo", BASE, HEAD)

    def test_reservation_is_read_back_exactly_before_spending(self):
        good = {"id": 7, "name": "dual-review-receipt", "head_sha": HEAD,
                "external_id": BASE + ":" + HEAD, "status": "in_progress",
                "app": {"slug": "github-actions"}}
        empty = {"total_count": 0, "check_runs": []}
        with patch.object(auto, "api", side_effect=[empty, {"id": 7}, good]):
            self.assertEqual(auto.reserve("example/repo", BASE, HEAD), 7)
        for change in ({"id": 8}, {"name": "x"}, {"head_sha": BASE}, {"external_id": "x"},
                       {"status": "completed"}, {"app": None}, {"app": {"slug": "other"}}):
            with patch.object(auto, "api", side_effect=[empty, {"id": 7}, {**good, **change}]):
                with self.assertRaises(ValueError):
                    auto.reserve("example/repo", BASE, HEAD)
        with patch.object(auto, "api", side_effect=[empty, {"id": None}]):
            with self.assertRaises(ValueError):
                auto.reserve("example/repo", BASE, HEAD)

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
            self.assertTrue(relay_exchange({"content": None, "tool_calls": [call(name)]})[1])
        for message in ({"tool_calls": [call("file_read")]},
                        {"tool_calls": [call("task_done"), call("code_search")]},
                        {"tool_calls": [call("Task_Done")]}, {"tool_calls": [call(None)]},
                        {"tool_calls": [{}]}, {"tool_calls": {"function": "file_read"}},
                        {"content": "x", "function_call": {"name": "file_read"}}):
            relay, forwarded = relay_exchange({"content": None, **message})
            self.assertFalse(forwarded)
            self.assertTrue(relay.halted)
            self.assertEqual((relay.response_reason, relay.completed), ("unexpected_tools", 0))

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
            auto.main()
            for lane, seconds in auto.LANE_SECONDS.items():
                deadline = getattr(h, lane).call_args.kwargs["attempt_deadline"]
                self.assertTrue(seconds <= deadline - start < seconds + 30)
        text = (Path(__file__).resolve().parents[1]
                / ".github/workflows/automatic-dual-review.yml").read_text()
        self.assertIn("timeout-minutes: 8", text)
        self.assertLess(sum(auto.LANE_SECONDS.values()), 8 * 60 - 60)
        self.assertIn("if: ${{ github.event.pull_request.head.repo.id"
                      " == github.event.repository.id }}", text)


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

    def test_response_inside_the_deadline_is_returned_whole(self):
        with self.serve(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n"):
            relay = auto.BoundedGuidanceSender(live=True, api_key="k",
                                               attempt_deadline=time.monotonic() + 20)
            self.assertEqual(relay._forward(b"{}"), b"xxx")
        self.assertIsNone(relay.stop_reason)


if __name__ == "__main__":
    unittest.main()
