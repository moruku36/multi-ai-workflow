import json
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from check_central_review_hub import (
    BASE,
    DIFF,
    ENV,
    HEAD,
    NOW,
    SNAPSHOTS,
    TARGET,
    Harness,
    binding,
    hub,
    pull,
    report,
)

import _central_review_hub_support as support
import automatic_dual_review as auto
import review_admission
import review_merge_gate


def _repeating_text(first_line, total_bytes):
    body_line = "x" * 63 + "\n"
    remaining = total_bytes - len(first_line)
    if remaining < 0 or remaining % len(body_line) != 0:
        raise ValueError("incompatible repeating text size")
    return first_line + body_line * (remaining // len(body_line))


def _commit_files(repo, files, message):
    for rel, content in files.items():
        dest = Path(repo) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8") if isinstance(content, str) else content
        dest.write_bytes(data)
    auto.git(repo, "add", "--all")
    auto.git(
        repo,
        "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "commit", "-m", message,
    )
    return auto.git(repo, "rev-parse", "HEAD").decode("ascii").strip()


class TestHubSourceReason(unittest.TestCase):
    def test_source_reason_projection_defensive(self):
        for member, expected in (
            (review_admission.SourceReason.SNAPSHOT_LIMIT, "snapshot_limit"),
            (review_admission.SourceReason.DIFF_LIMIT, "diff_limit"),
            (review_admission.SourceReason.PATH_LIMIT, "path_limit"),
            (review_admission.SourceReason.CONTROL_PATH, "control_path"),
            (review_admission.SourceReason.UNSUPPORTED_BLOB, "unsupported_blob"),
        ):
            exc = review_admission.SourceRejected(member, "original msg")
            self.assertIsInstance(exc, ValueError)
            self.assertEqual(str(exc), "original msg")
            self.assertEqual(review_admission.source_reason(exc), expected)

        with self.assertRaises(TypeError):
            review_admission.SourceRejected("snapshot_limit", "bad")

        class SpoofedAttrError(ValueError):
            def __init__(self, reason):
                super().__init__("RAW_LEAK @nobody ```")
                self.reason = reason

        class SubclassedRejected(review_admission.SourceRejected):
            pass

        mutated = review_admission.SourceRejected(
            review_admission.SourceReason.SNAPSHOT_LIMIT, "msg")
        mutated.reason = "malformed\n```"

        uninit = review_admission.SourceRejected.__new__(review_admission.SourceRejected)

        for bad_exc in (
            ValueError("snapshot_limit"),
            hub.Blocked("RAW_LEAK @nobody ```"),
            SpoofedAttrError(review_admission.SourceReason.SNAPSHOT_LIMIT),
            SpoofedAttrError("snapshot_limit"),
            SubclassedRejected(review_admission.SourceReason.SNAPSHOT_LIMIT, "sub"),
            mutated,
            uninit,
        ):
            self.assertEqual(review_admission.source_reason(bad_exc), "unknown")

    def test_real_collect_snapshot_limits_control_and_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            auto.git(tmp, "init")
            base_a = _repeating_text("a" * 63 + "\n", 32768)
            base_sha = _commit_files(tmp, {"a.txt": base_a}, "base")

            head_65535 = _commit_files(
                tmp, {"a.txt": _repeating_text("b" * 62 + "\n", 32767)}, "65535")
            meta_5, diff_5, snaps_5 = auto.collect(tmp, base_sha, head_65535)
            self.assertEqual(meta_5["head_sha"], head_65535)
            self.assertLess(len(diff_5.encode("utf-8")), 1024)
            self.assertEqual(len(snaps_5["a.txt"][0]) + len(snaps_5["a.txt"][1]), 65535)

            auto.git(tmp, "checkout", "-f", base_sha)
            head_65536 = _commit_files(
                tmp, {"a.txt": _repeating_text("b" * 63 + "\n", 32768)}, "65536")
            meta_6, diff_6, snaps_6 = auto.collect(tmp, base_sha, head_65536)
            self.assertEqual(meta_6["head_sha"], head_65536)
            self.assertLess(len(diff_6.encode("utf-8")), 1024)
            self.assertEqual(len(snaps_6["a.txt"][0]) + len(snaps_6["a.txt"][1]), 65536)

            auto.git(tmp, "checkout", "-f", base_sha)
            head_65537 = _commit_files(
                tmp, {"a.txt": _repeating_text("b" * 64 + "\n", 32769)}, "65537")
            with self.assertRaises(review_admission.SourceRejected) as ctx:
                auto.collect(tmp, base_sha, head_65537)
            self.assertIs(ctx.exception.reason, review_admission.SourceReason.SNAPSHOT_LIMIT)
            self.assertEqual(review_admission.source_reason(ctx.exception), "snapshot_limit")
            self.assertEqual(str(ctx.exception), "source snapshots exceed budget")

            auto.git(tmp, "checkout", "-f", base_sha)
            head_control = _commit_files(
                tmp, {".opencodereview/config.json": "{}\n"}, "control")
            with self.assertRaises(review_admission.SourceRejected) as ctx:
                auto.collect(tmp, base_sha, head_control)
            self.assertIs(ctx.exception.reason, review_admission.SourceReason.CONTROL_PATH)
            self.assertEqual(review_admission.source_reason(ctx.exception), "control_path")
            self.assertEqual(str(ctx.exception), "control path unsupported")

            auto.git(tmp, "checkout", "-f", base_sha)
            head_binary = _commit_files(
                tmp, {"bin.dat": b"bin\x00data\n"}, "binary")
            with self.assertRaises(review_admission.SourceRejected) as ctx:
                auto.collect(tmp, base_sha, head_binary)
            self.assertIs(ctx.exception.reason, review_admission.SourceReason.UNSUPPORTED_BLOB)
            self.assertEqual(review_admission.source_reason(ctx.exception), "unsupported_blob")

        with tempfile.TemporaryDirectory() as tmp2:
            auto.git(tmp2, "init")
            two_base = _commit_files(
                tmp2,
                {
                    "a.txt": _repeating_text("a" * 63 + "\n", 16384),
                    "b.txt": _repeating_text("c" * 63 + "\n", 16384),
                },
                "two-base",
            )
            two_over = _commit_files(
                tmp2,
                {
                    "a.txt": _repeating_text("b" * 63 + "\n", 16384),
                    "b.txt": _repeating_text("d" * 64 + "\n", 16385),
                },
                "two-over",
            )
            with self.assertRaises(review_admission.SourceRejected) as ctx:
                auto.collect(tmp2, two_base, two_over)
            self.assertIs(ctx.exception.reason, review_admission.SourceReason.SNAPSHOT_LIMIT)
            self.assertEqual(review_admission.source_reason(ctx.exception), "snapshot_limit")

    def test_harness_real_collect_oversized_then_next_and_no_retry(self):
        sentinel = "SENTINEL_SECRET_BODY_"
        with tempfile.TemporaryDirectory() as tmp:
            auto.git(tmp, "init")
            local_base = _commit_files(
                tmp, {"a.txt": _repeating_text(sentinel + "a" * 42 + "\n", 32768)}, "base")
            local_over = _commit_files(
                tmp, {"a.txt": _repeating_text(sentinel + "b" * 43 + "\n", 32769)}, "over")

            h = Harness(self)
            next_head = "c" * 40
            h.memory.pulls[TARGET] = [
                pull(1),
                pull(2, next_head, updated="2030-01-02T02:00:00Z"),
            ]

            @contextmanager
            def source(repository_name, base, head):
                self.assertEqual(repository_name, TARGET)
                self.assertFalse(h.memory.unread_writes)
                self.assertEqual(h.receipts()[-1]["head_sha"], head)
                self.assertEqual(report(h.receipts()[-1])["status"], "RESERVED_OUTCOME_UNKNOWN")
                if head == HEAD:
                    self.assertEqual(len(h.ledger()), 1)
                    self.assertTrue(json.loads(h.ledger()[0]["output"]["summary"])["consumed"])
                    h.lanes.assert_not_called()
                    auto.collect(tmp, local_base, local_over)
                    raise AssertionError("collect should have rejected oversized snapshot")
                self.assertEqual(head, next_head)
                self.assertEqual(len(h.ledger()), 2)
                h.lanes.assert_not_called()
                yield binding(base, head), DIFF, deepcopy(SNAPSHOTS)

            h.sources.side_effect = source
            result = h.controller().run(ENV)
            first, second = h.receipts()
            failed = report(first)

            self.assertEqual(
                result,
                {
                    "status": "BLOCKED_OR_UNKNOWN",
                    "reservations": 2,
                    "completed": 1,
                    "failed_or_unknown": 1,
                },
            )
            self.assertEqual(first["head_sha"], HEAD)
            self.assertEqual(first["external_id"], BASE + ":" + HEAD)
            self.assertEqual(first["status"], "completed")
            self.assertEqual(first["conclusion"], "failure")
            self.assertEqual(failed["status"], "SOURCE_BLOCKED_OR_UNKNOWN")
            self.assertEqual(failed["source_reason"], "snapshot_limit")
            self.assertEqual(failed["lanes"], {})
            self.assertFalse(failed["merge_authorized"])
            self.assertFalse(failed["review_quality_accepted"])

            summary = first["output"]["summary"]
            before_fence, fence, _ = summary.partition("```json")
            self.assertEqual(fence, "```json")
            self.assertIn("Manual review is required", before_fence)
            self.assertIn("source_reason", before_fence)
            self.assertIn("65536", before_fence)
            self.assertNotIn("Manual review is required", second["output"]["summary"])

            serialized = json.dumps(h.receipts())
            self.assertNotIn(sentinel, serialized)
            self.assertNotIn(tmp, serialized)
            self.assertNotIn(local_over, serialized)

            self.assertEqual(second["head_sha"], next_head)
            self.assertEqual(report(second)["status"], "BOTH_RECORDED_NOT_ACCEPTED")
            self.assertNotIn("source_reason", report(second))
            self.assertEqual(
                [c.args[0] for c in h.lanes.call_args_list],
                ["alibaba", "cloudflare"],
            )
            self.assertEqual(len(h.ledger()), 2)
            self.assertTrue(json.loads(h.ledger()[0]["output"]["summary"])["consumed"])

            again = h.controller().run(ENV)
            self.assertEqual(again["reservations"], 0)
            self.assertEqual(h.sources.call_count, 2)
            self.assertEqual(h.lanes.call_count, 2)
            self.assertEqual(len(h.receipts()), 2)

    def test_spoofed_exception_and_binding_mismatch_are_unknown(self):
        class SpoofedError(ValueError):
            def __init__(self):
                super().__init__("RAW_SECRET_SPOOF @user ```")
                self.reason = review_admission.SourceReason.SNAPSHOT_LIMIT

        h1 = Harness(self)
        h1.memory.pulls[TARGET] = [pull(1)]

        @contextmanager
        def spoof_source(repository_name, base, head):
            raise SpoofedError()
            yield

        h1.sources.side_effect = spoof_source
        h1.controller().run(ENV)
        failed1 = report(h1.receipts()[0])
        self.assertEqual(failed1["status"], "SOURCE_BLOCKED_OR_UNKNOWN")
        self.assertEqual(failed1["source_reason"], "unknown")
        self.assertNotIn("RAW_SECRET_SPOOF", json.dumps(h1.receipts()))
        h1.lanes.assert_not_called()

        h2 = Harness(self)
        h2.memory.pulls[TARGET] = [pull(1)]

        @contextmanager
        def mismatch_source(repository_name, base, head):
            yield binding(base, "f" * 40), DIFF, deepcopy(SNAPSHOTS)

        h2.sources.side_effect = mismatch_source
        h2.controller().run(ENV)
        failed2 = report(h2.receipts()[0])
        self.assertEqual(failed2["status"], "SOURCE_BLOCKED_OR_UNKNOWN")
        self.assertEqual(failed2["source_reason"], "unknown")
        h2.lanes.assert_not_called()

    def test_merge_gate_accepts_old_and_new_source_blocked_receipts(self):
        h = Harness(self)
        h.memory.pulls[TARGET] = [pull(1)]

        @contextmanager
        def reject_source(repository_name, base, head):
            raise review_admission.SourceRejected(
                review_admission.SourceReason.SNAPSHOT_LIMIT,
                "source snapshots exceed budget",
            )
            yield

        h.sources.side_effect = reject_source
        h.controller().run(ENV)
        first = h.receipts()[0]

        new_row = {
            **first,
            "app": {"id": 1},
            "external_id": BASE + ":" + HEAD,
            "status": "completed",
            "conclusion": "failure",
        }
        old_report = dict(report(first))
        self.assertEqual(old_report.pop("source_reason"), "snapshot_limit")
        old_summary = (
            "Partial source-only review; builder independence is not checked here. "
            "Untrusted finding previews require human resolution. No quality acceptance "
            "or merge authorization. Unknown outcomes consume reservations.\n\n```json\n"
            + json.dumps(old_report, sort_keys=True)
            + "\n```"
        )
        old_row = {
            **new_row,
            "output": {"title": "Central review receipt", "summary": old_summary},
        }

        expected = ({("manual_required", "source_unsupported_or_oversized")}, None)
        self.assertEqual(
            review_merge_gate.review_facts(
                [old_row], app_id=1, base=BASE, head=HEAD, now=NOW),
            expected,
        )
        self.assertEqual(
            review_merge_gate.review_facts(
                [new_row], app_id=1, base=BASE, head=HEAD, now=NOW),
            expected,
        )


class TestCollectEdgeLimits(unittest.TestCase):
    def _run_mock_collect(self, raw_diff, path_count):
        base = "a" * 40
        head = "b" * 40
        paths_bytes = b"".join(f"a{i}\0".encode("ascii") for i in range(path_count))

        def fake_git(repo, *args):
            if args[0] == "merge-base":
                return base.encode("ascii") + b"\n"
            if args[0] == "diff" and "--binary" in args:
                return raw_diff
            if args[0] == "diff" and "--name-only" in args:
                return paths_bytes
            if args[0] == "ls-tree":
                return b""
            raise AssertionError(f"unexpected git call: {args!r}")

        with patch.object(auto, "git", side_effect=fake_git):
            return auto.collect("/mock-repo", base, head)

    def test_raw_diff_bytes_65536_passes_and_65537_fails(self):
        meta, diff, snaps = self._run_mock_collect(b"d" * 65536, 1)
        self.assertEqual(len(diff), 65536)
        self.assertEqual(meta["base_sha"], "a" * 40)
        self.assertEqual(snaps, {"a0": [None, None]})

        with self.assertRaises(review_admission.SourceRejected) as ctx:
            self._run_mock_collect(b"d" * 65537, 1)
        self.assertIs(ctx.exception.reason, review_admission.SourceReason.DIFF_LIMIT)
        self.assertEqual(review_admission.source_reason(ctx.exception), "diff_limit")
        self.assertEqual(str(ctx.exception), "empty, binary or oversized diff")

    def test_changed_paths_20_passes_and_21_fails(self):
        _, _, snaps = self._run_mock_collect(b"diff\n", 20)
        self.assertEqual(len(snaps), 20)

        with self.assertRaises(review_admission.SourceRejected) as ctx:
            self._run_mock_collect(b"diff\n", 21)
        self.assertIs(ctx.exception.reason, review_admission.SourceReason.PATH_LIMIT)
        self.assertEqual(review_admission.source_reason(ctx.exception), "path_limit")
        self.assertEqual(str(ctx.exception), "too many changed paths")


class ImmutableSourcesSourceReasonTests(unittest.TestCase):
    class _CompletedProcess:
        returncode = 0

        def poll(self):
            return 0

        def wait(self):
            return 0

    @staticmethod
    def _stub_setup_git(args):
        cmd = args[0] if args else ""
        if cmd in ("init", "fetch"):
            return b""
        if cmd == "rev-parse":
            return (args[2].split("^", 1)[0] + "\n").encode()
        return None

    def _run_and_assert_rejected(self, expected_reason):
        h = Harness(self)
        h.sources.side_effect = (
            lambda repository, base, head: support.immutable_sources(
                auto,
                support.load_config()["limits"],
                time.monotonic() + 30,
                repository,
                base,
                head,
            )
        )
        h.controller().run(ENV)
        h.sources.assert_called_once()
        h.lanes.assert_not_called()
        receipts = h.receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["conclusion"], "failure")
        failed = report(receipts[0])
        self.assertEqual(failed["status"], "SOURCE_BLOCKED_OR_UNKNOWN")
        self.assertEqual(failed["source_reason"], expected_reason)

    def test_immutable_sources_rejects_nested_control_path(self):
        original_auto_git = auto.git
        snapshots = {
            **SNAPSHOTS,
            "src/nested/.opencodereview/config.json": ["{}\n"],
        }

        def fake_run(git_self, repo, *args, **kwargs):
            out = self._stub_setup_git(args)
            if out is not None:
                return out
            raise AssertionError(f"unexpected git command: {args!r}")

        with patch.object(support.shutil, "which", return_value="/offline/git"), \
             patch.object(support.SafeGit, "run", new=fake_run), \
             patch.object(
                 auto, "collect", return_value=(binding(), DIFF, snapshots)
             ) as mock_collect:
            self._run_and_assert_rejected("control_path")

        mock_collect.assert_called_once()
        self.assertEqual(mock_collect.call_args.args[1:], (BASE, HEAD))
        self.assertIs(auto.git, original_auto_git)

    def test_immutable_sources_blocks_oversized_raw_diff_as_unknown(self):
        oversized = support.load_config()["limits"]["git_output_bytes"] + 1
        original_run = support.SafeGit.run
        original_auto_git = auto.git
        observed = {"popen": [], "written": [], "blocked": False, "other": None}

        def fake_popen(command, *args, **kwargs):
            observed["popen"].append(list(command))
            stdout = kwargs["stdout"]
            stdout.write(b"x" * oversized)
            stdout.flush()
            observed["written"].append(stdout.tell())
            return self._CompletedProcess()

        def fake_run(git_self, repo, *args, **kwargs):
            out = self._stub_setup_git(args)
            if out is not None:
                return out
            if args[:1] == ("merge-base",):
                return (binding()["base_sha"] + "\n").encode()
            if args[:1] == ("diff",):
                try:
                    return original_run(git_self, repo, *args, **kwargs)
                except support.Blocked:
                    observed["blocked"] = True
                    raise
                except BaseException as exc:
                    observed["other"] = exc
                    raise
            raise AssertionError(f"unexpected git command: {args!r}")

        with patch.object(support.shutil, "which", return_value="/offline/git"), \
             patch.object(support.SafeGit, "run", new=fake_run), \
             patch.object(support.subprocess, "Popen", side_effect=fake_popen):
            self._run_and_assert_rejected("unknown")

        self.assertEqual(len(observed["popen"]), 1)
        self.assertIn("diff", observed["popen"][0])
        self.assertEqual(observed["written"], [oversized])
        self.assertTrue(observed["blocked"])
        self.assertIsNone(observed["other"])
        self.assertIs(auto.git, original_auto_git)
