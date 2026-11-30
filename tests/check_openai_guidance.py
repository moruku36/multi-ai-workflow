"""Offline cases for the OpenAI security lane. The transport is always replaced."""
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import _central_review_hub_support as support
import automatic_dual_review as auto
import ocr_mimo_connection as connection
import openai_guidance as guidance
import review_providers as providers

SOURCES = {"src/a.py": ["x = 1\n", "x = 2\n"]}
KEYS = {"MIMO_API_KEY": "xiaomi-dummy-key", "OPENAI_API_KEY": "openai-dummy-key"}
FINDING = {"path": "src/a.py", "start_line": 1, "end_line": 1, "content": "boundary"}
UNSAFE = "PRIVATE_PROVIDER_TEXT"


def answer(**changes):
    message = changes.pop("message", {"role": "assistant", "refusal": None, "content": json.dumps(
        {"findings": [FINDING], "unresolved": ["gap"]})})
    choice = {"index": 0, "finish_reason": changes.pop("finish", "stop"), "message": message}
    return {"id": "x", "object": "chat.completion", "model": "gpt-6.1-terra",
            "choices": [choice], "usage": {"prompt_tokens": 30, "completion_tokens": 9,
                                           "total_tokens": 39}, **changes}


class Wire:
    """Records the HTTPS request; no socket is ever opened."""

    def __init__(self, body, status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status, self.hosts, self.requests = status, [], []

    def __call__(self, host, timeout):
        self.hosts.append((host, timeout))
        return self

    def connect(self):
        pass

    def request(self, method, path, body, headers):
        self.requests.append((method, path, body, headers))
        if self.status is None:
            raise TimeoutError(UNSAFE)

    def getresponse(self):
        return SimpleNamespace(status=self.status, read=lambda size: self.body[:size])

    def close(self):
        pass


def run(wire, **kwargs):
    with patch.dict(os.environ, KEYS, clear=True), \
            patch.object(auto.dual_review, "verify_skill", return_value="a" * 40), \
            patch.object(auto.Path, "read_text", return_value="guidance text"), \
            patch.object(connection.http.client, "HTTPSConnection", wire):
        return auto.cloudflare("diff text", SOURCES, **kwargs)


class OpenAIGuidanceCases(unittest.TestCase):
    def failure(self, wire, **kwargs):
        with self.assertRaises(auto.LaneError) as caught:
            run(wire, **kwargs)
        result = caught.exception.diagnostics
        self.assertNotIn(UNSAFE, json.dumps(result))
        self.assertNotIn("dummy-key", json.dumps(result))
        return result

    def test_exact_request_reaches_only_openai_with_only_its_key(self):
        wire = Wire(answer())
        result = run(wire)
        self.assertEqual(wire.hosts, [("api.openai.com", guidance.TIMEOUT)])
        (method, path, body, headers), = wire.requests
        self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
        self.assertEqual(headers["Authorization"], "Bearer " + KEYS["OPENAI_API_KEY"])
        self.assertNotIn(KEYS["MIMO_API_KEY"], json.dumps(headers) + body.decode())
        payload = json.loads(body)
        self.assertEqual(set(payload), {"model", "stream", "store", "max_completion_tokens",
                                        "reasoning_effort", "response_format", "messages"})
        self.assertEqual((payload["model"], payload["stream"], payload["store"]),
                         ("gpt-6.1-terra", False, False))
        self.assertIn("guidance text", payload["messages"][0]["content"])
        self.assertEqual(json.loads(payload["messages"][1]["content"]),
                         {"untrusted_diff": "diff text", "untrusted_sources": SOURCES})
        self.assertEqual((result["reviewer_provider"], result["reviewer_model"]),
                         ("openai", "gpt-6.1-terra"))
        self.assertEqual((result["findings"], result["unresolved"]), ([FINDING], ["gap"]))
        self.assertEqual((result["http_attempts"], result["completed_responses"]), (1, 1))

    def test_schema_is_strict_at_every_object(self):
        payload = json.loads(guidance.build_guidance_body("d", SOURCES, "g"))
        form = payload["response_format"]
        self.assertEqual((form["type"], form["json_schema"]["strict"]), ("json_schema", True))

        def walk(node):
            if node["type"] == "object":
                self.assertIs(node["additionalProperties"], False)
                self.assertEqual(node["required"], list(node["properties"]))
                for child in node["properties"].values():
                    walk(child)
            elif node["type"] == "array":
                walk(node["items"])

        walk(form["json_schema"]["schema"])

    def test_model_must_be_exact_or_its_dated_snapshot(self):
        dated = "gpt-6.1-terra-2026-10-01"
        self.assertEqual(run(Wire(answer(model=dated)))["reviewer_model"], dated)
        for model in ("gpt-6.1-terra-mini", "gpt-6.2-sol", "mimo-v2.6-pro", "GPT-6.1-terra",
                      dated + "x", dated + "\n", ""):
            result = self.failure(Wire(answer(model=model)))
            self.assertEqual((result["failure_stage"], result["response_reason"]),
                             ("response_validation", "model_mismatch"))
        self.assertEqual(self.failure(Wire(answer(model=None)))["response_reason"],
                         "malformed_response")

    def test_truncation_refusal_filter_and_tools_never_complete(self):
        cases = ((answer(finish="length"), "length_stop"),
                 (answer(finish="content_filter"), "content_filtered"),
                 (answer(message={"content": None, "refusal": UNSAFE}), "refused"),
                 # A refusal beside valid JSON is still a refusal.
                 (answer(message={"content": '{"findings":[],"unresolved":[]}',
                                  "refusal": UNSAFE}), "refused"),
                 (answer(message={"content": "{}", "tool_calls": [{}]}), "unexpected_tools"),
                 ({**answer(), "choices": []}, "malformed_response"),
                 (b"not json", "malformed_response"))
        for body, reason in cases:
            result = self.failure(Wire(body))
            self.assertEqual(result["response_reason"], reason)
            self.assertEqual((result["http_attempts"], result["completed_responses"]), (1, 0))
            self.assertIs(result["relay_halted"], True)
        # A finished but unusable answer completed HTTP, never the lane.
        result = self.failure(Wire(answer(message={"content": " "})))
        self.assertEqual((result["failure_stage"], result["response_reason"]),
                         ("report_parse", "malformed_response"))

    def test_findings_outside_the_reviewed_source_are_rejected(self):
        for change in ({"path": "other.py"}, {"end_line": 2}, {"start_line": 0}, {"content": ""}):
            body = json.dumps({"findings": [{**FINDING, **change}], "unresolved": []})
            result = self.failure(Wire(answer(message={"content": body})))
            self.assertEqual(result["failure_stage"], "findings_validation")

    def test_http_failure_is_one_attempt_without_fallback(self):
        for status in (400, 401, 404, 429, 500, 302):
            wire = Wire(UNSAFE.encode(), status)
            result = self.failure(wire)
            self.assertEqual((result["failure_stage"], result["provider_http_status"]),
                             ("request_http", status))
            self.assertEqual((len(wire.requests), result["http_attempts"]), (1, 1))
            self.assertEqual({host for host, _timeout in wire.hosts}, {"api.openai.com"})
        result = self.failure(Wire(b"", None))
        self.assertEqual(result["http_attempts"], 1)
        self.assertNotIn("provider_http_status", result)

    def test_caps_deadline_and_size_stop_before_any_connection(self):
        for kwargs, reason in (({"attempt_cap": 0}, "attempt_cap"),
                               ({"attempt_deadline": time.monotonic() - 1}, "deadline")):
            wire = Wire(answer())
            self.assertEqual(self.failure(wire, **kwargs)["stop_reason"], reason)
            self.assertEqual(wire.hosts, [])
        wire = Wire(answer())
        run(wire, attempt_deadline=time.monotonic() + 20)
        self.assertLessEqual(wire.hosts[0][1], 20)
        sender = guidance.BoundedGuidanceSender(live=True, api_key="k")
        with self.assertRaises(ValueError):
            sender._forward(b"x" * (auto.MAX_GUIDANCE_REQUEST_BYTES + 1))
        with self.assertRaises(connection.ProbeError):
            sender.exchange(b"{}", "Bearer " + sender.token, "/v1/chat/completions")

    def test_missing_key_never_uses_the_other_provider(self):
        for present in ({"MIMO_API_KEY": "k"}, {"OPENAI_API_KEY": "k"},
                        {"MIMO_API_KEY": "k", "OPENAI_API_KEY": ""},
                        {"MIMO_API_KEY": "k", "OPENAI_API_KEY": "a\nb"}, {}):
            self.assertFalse(providers.keys_present(present))
        self.assertTrue(providers.keys_present(KEYS))
        wire = Wire(answer())
        with patch.dict(os.environ, {"MIMO_API_KEY": "k"}, clear=True), \
                patch.object(auto.dual_review, "verify_skill", return_value="a" * 40), \
                patch.object(auto.Path, "read_text", return_value="g"), \
                patch.object(connection.http.client, "HTTPSConnection", wire):
            with self.assertRaises(auto.LaneError):
                auto.cloudflare("d", SOURCES)
        self.assertEqual(wire.hosts, [])

    def test_controller_without_both_keys_stops_before_any_reservation(self):
        from check_review_preflight import offline
        for missing in KEYS:
            with offline() as h, patch.dict(auto.os.environ):
                del auto.os.environ[missing]
                with self.assertRaises(ValueError):
                    auto.run_review(h.event['pull_request'], 'example/repo')
                for seam in (h.git, h.reserve, h.api, h.alibaba, h.cloudflare):
                    seam.assert_not_called()
                self.assertEqual(json.loads(h.receipt.read_bytes())["status"],
                                 "PREFLIGHT_REJECTED")

    def test_xiaomi_lane_transport_is_unchanged(self):
        wire = Wire(answer(model=connection.MODEL))
        relay = auto.BoundedReviewRelay(live=True, api_key=KEYS["MIMO_API_KEY"])
        with patch.object(connection.http.client, "HTTPSConnection", wire):
            relay._forward(json.dumps({"model": connection.MODEL}).encode())
        self.assertEqual(wire.hosts, [("api.xiaomimimo.com", connection.REQUEST_TIMEOUT)])
        self.assertEqual(wire.requests[0][3]["Authorization"], "Bearer " + KEYS["MIMO_API_KEY"])
        self.assertEqual(connection.MODEL, providers.REVIEWERS["alibaba"]["model"])

    def test_central_receipt_records_the_actual_provider_per_lane(self):
        record = support.lane_metadata(auto, "cloudflare", run(Wire(answer())))
        self.assertEqual((record["reviewer_provider"], record["reviewer_model"]),
                         ("openai", "gpt-6.1-terra"))
        self.assertEqual((record["finding_count"], record["gap_count"]), (1, 1))
        wrong = {**run(Wire(answer())), "reviewer_model": "mimo-v2.6-pro"}
        with self.assertRaises(ValueError):
            support.lane_metadata(auto, "cloudflare", wrong)

    def test_unsafe_status_values_never_reach_a_receipt(self):
        for value in (UNSAFE, True, 99, 600, 200, 4.5, None):
            result = auto.safe_diagnostics("cloudflare", {"provider_http_status": value})
            self.assertNotIn("provider_http_status", result)


if __name__ == "__main__":
    unittest.main()
