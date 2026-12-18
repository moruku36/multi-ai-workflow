"""Exactly two authored offline cases. NOT executed; no execution budget added."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import central_review_readiness as readiness


class ReadinessCases(unittest.TestCase):
    def fixture(self, diff_size, blob_size):
        def git(*args, **kwargs):
            if args[0] in ("rev-parse", "merge-base"):
                return b"a" * 40 + b"\n"
            if args[0] == "ls-tree":
                return b"100644 blob " + b"b" * 40 + b" " + str(blob_size).encode() + b"\tapp.py\0"
            if "--name-only" in args:
                return b"app.py\0"
            return b"x" * diff_size
        return patch.object(readiness, "git", side_effect=git)

    def test_local_sizes_never_grant_external_authority(self):
        with self.fixture(10, 12), patch.object(readiness, "policy_observations", return_value={
                "config_flags_observed": {"enabled": True, "paid_execution_authorized": True}}):
            result = readiness.readiness()
        self.assertEqual(result["local_diff"]["diff_bytes"], 10)
        self.assertEqual(result["local_diff"]["before_after_blob_bytes"], 24)
        self.assertEqual(result["status"], "PENDING_NOT_AUTHORIZED")
        self.assertFalse(result["live_acceptance"])
        self.assertEqual(set(result["stages"].values()), {"PENDING_EXTERNAL_EVIDENCE"})

    def test_oversized_diff_and_snapshots_stay_blocked(self):
        with self.fixture(65537, 32769):
            result = readiness.measure()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["diff_bytes"], 65537)
        self.assertEqual(result["before_after_blob_bytes"], 65538)
        self.assertEqual(set(result["blockers"]), {"diff_cap", "snapshot_cap"})
        self.assertEqual(result["caps"], {"paths": 20, "diff_bytes": 65536,
                                          "before_after_blob_bytes": 65536})


import json

ORIGIN_SHA = "1" * 40
HEAD_SHA = "2" * 40
BASE_SHA = "3" * 40
BLOB_OID = b"f" * 40


def _ls_entry(path, size, mode=b"100644", kind=b"blob", oid=BLOB_OID):
    raw_path = path.encode("utf-8") if isinstance(path, str) else path
    size_bytes = f"{size:>7}".encode("ascii") if isinstance(size, int) else size
    return mode + b" " + kind + b" " + oid + b" " + size_bytes + b"\t" + raw_path + b"\0"


def _mock_git_fixture(trees=None, names=None, diff=b"d" * 16):
    trees = {} if trees is None else trees
    if names is None:
        names = b"".join(p.encode("utf-8") + b"\0" for p in trees)
    ls_tree_calls = []
    name_args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                 "--name-only", "-z", BASE_SHA, HEAD_SHA, "--")
    diff_args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                 "--binary", BASE_SHA, HEAD_SHA, "--")

    def fake_git(*args, **kwargs):
        if set(kwargs) != {"deadline"} or not isinstance(kwargs["deadline"], float):
            raise AssertionError(f"unexpected kwargs: {kwargs!r}")
        if args == ("rev-parse", "--verify", "refs/remotes/origin/main^{commit}"):
            return ORIGIN_SHA.encode("ascii") + b"\n"
        if args == ("rev-parse", "--verify", "HEAD^{commit}"):
            return HEAD_SHA.encode("ascii") + b"\n"
        if args == ("merge-base", ORIGIN_SHA, HEAD_SHA):
            return BASE_SHA.encode("ascii") + b"\n"
        if args == name_args:
            if isinstance(names, BaseException):
                raise names
            return names
        if args == diff_args:
            if isinstance(diff, BaseException):
                raise diff
            return diff
        if (len(args) == 6 and args[:3] == ("ls-tree", "-l", "-z")
                and args[3] in (BASE_SHA, HEAD_SHA) and args[4] == "--"
                and args[5].startswith(":(literal)")):
            ref, path = args[3], args[5][len(":(literal)"):]
            ls_tree_calls.append((ref, path))
            if path not in trees:
                raise AssertionError(f"unexpected ls-tree path: {path!r}")
            side = trees[path][0 if ref == BASE_SHA else 1]
            if isinstance(side, BaseException):
                raise side
            if side is None:
                return b""
            if isinstance(side, bytes):
                return side
            return _ls_entry(path, side)
        raise AssertionError(f"unexpected git args: {args!r}")

    return patch.object(readiness, "git", side_effect=fake_git), ls_tree_calls


class SnapshotAttributionCases(unittest.TestCase):
    def test_snapshot_reason_pure_table(self):
        table = [
            (None, None, "incomplete"),
            (0, 0, "within"),
            (65535, 65535, "within"),
            (65536, 65536, "within"),
            (65537, 65537, "pair_over"),
            (65537, 65536, "aggregate_only"),
            (65536, 32768, "within"),
            (131074, 65537, "pair_over"),
        ]
        for total, largest, expected in table:
            with self.subTest(total=total, largest=largest):
                self.assertEqual(readiness.snapshot_reason(total, largest), expected)
        for bad in ((None, 0), (0, None), (-1, 0), (10, 11), (True, False)):
            with self.subTest(bad=bad):
                self.assertEqual(readiness.snapshot_reason(*bad), "incomplete")

    def test_pair_boundaries_aggregate_only_and_many_overs(self):
        cases = [
            ("pair_65535", {"a.py": (32768, 32767)}, "LOCAL_SIZE_CAPS_ONLY", 65535, 65535, "within", set()),
            ("pair_65536", {"a.py": (32768, 32768)}, "LOCAL_SIZE_CAPS_ONLY", 65536, 65536, "within", set()),
            ("pair_65537", {"a.py": (32769, 32768)}, "BLOCKED", 65537, 65537, "pair_over", {"snapshot_cap"}),
            ("agg_eq_max", {"a.py": (32768, 32768), "b.py": (1, 0)}, "BLOCKED", 65537, 65536, "aggregate_only", {"snapshot_cap"}),
            ("within_split", {"a.py": (16384, 16384), "b.py": (16384, 16384)}, "LOCAL_SIZE_CAPS_ONLY", 65536, 32768, "within", set()),
            ("many_overs", {"a.py": (32769, 32768), "b.py": (40000, 40000)}, "BLOCKED", 145537, 80000, "pair_over", {"snapshot_cap"}),
        ]
        for label, trees, status, total, largest, reason, blockers in cases:
            with self.subTest(case=label):
                ctx, _ = _mock_git_fixture(trees=trees)
                with ctx:
                    res = readiness.measure()
                self.assertEqual(res["status"], status)
                self.assertEqual(res["before_after_blob_bytes"], total)
                self.assertEqual(res["max_pair_bytes"], largest)
                self.assertEqual(res["snapshot_reason"], reason)
                self.assertEqual(set(res["blockers"]), blockers)

    def test_add_delete_and_tabs_newlines_in_names(self):
        trees = {"add.py": (None, 100), "del.py": (200, None), "dir/a\tb\nc.txt": (30, 40)}
        ctx, _ = _mock_git_fixture(trees=trees)
        with ctx:
            res = readiness.measure()
        self.assertEqual(res["status"], "LOCAL_SIZE_CAPS_ONLY")
        self.assertEqual(res["paths"], 3)
        self.assertEqual(res["before_after_blob_bytes"], 370)
        self.assertEqual(res["max_pair_bytes"], 200)
        self.assertEqual(res["snapshot_reason"], "within")
        self.assertEqual(res["blockers"], [])

        ctx_over, _ = _mock_git_fixture(trees={"add.py": (None, 65537)})
        with ctx_over:
            res_over = readiness.measure()
        self.assertEqual(res_over["status"], "BLOCKED")
        self.assertEqual(res_over["before_after_blob_bytes"], 65537)
        self.assertEqual(res_over["max_pair_bytes"], 65537)
        self.assertEqual(res_over["snapshot_reason"], "pair_over")
        self.assertEqual(set(res_over["blockers"]), {"snapshot_cap"})

    def test_path_cap_20_and_21_no_traversal_with_control_path(self):
        trees20 = {f"p{i}.py": (10, 10) for i in range(20)}
        ctx20, calls20 = _mock_git_fixture(trees=trees20)
        with ctx20:
            res20 = readiness.measure()
        self.assertEqual(res20["status"], "LOCAL_SIZE_CAPS_ONLY")
        self.assertEqual(res20["paths"], 20)
        self.assertEqual(res20["before_after_blob_bytes"], 400)
        self.assertEqual(res20["max_pair_bytes"], 20)
        self.assertEqual(res20["snapshot_reason"], "within")
        self.assertEqual(len(calls20), 40)

        names21 = b"".join(f"p{i}.py\0".encode() for i in range(20)) + b".github/ci.yml\0"
        ctx21, calls21 = _mock_git_fixture(names=names21)
        with ctx21:
            res21 = readiness.measure()
        self.assertEqual(res21["status"], "BLOCKED")
        self.assertEqual(res21["paths"], 21)
        self.assertIsNone(res21["before_after_blob_bytes"])
        self.assertIsNone(res21["max_pair_bytes"])
        self.assertEqual(res21["snapshot_reason"], "incomplete")
        self.assertEqual(set(res21["blockers"]), {"path_cap", "control_path"})
        self.assertEqual(calls21, [])

    def test_diff_cap_truncation_and_metadata_failure(self):
        ctx_eq, _ = _mock_git_fixture(trees={"a.py": (10, 10)}, diff=b"x" * 65536)
        with ctx_eq:
            res_eq = readiness.measure()
        self.assertEqual(res_eq["status"], "LOCAL_SIZE_CAPS_ONLY")
        self.assertEqual(res_eq["diff_bytes"], 65536)
        self.assertNotIn("diff_bytes_at_least", res_eq)

        ctx_over, _ = _mock_git_fixture(trees={"a.py": (10, 10)}, diff=b"x" * 65537)
        with ctx_over:
            res_over = readiness.measure()
        self.assertEqual(res_over["status"], "BLOCKED")
        self.assertEqual(res_over["diff_bytes"], 65537)
        self.assertEqual(res_over["before_after_blob_bytes"], 20)
        self.assertEqual(res_over["snapshot_reason"], "within")
        self.assertEqual(set(res_over["blockers"]), {"diff_cap"})

        ctx_trunc, _ = _mock_git_fixture(trees={"a.py": (32768, 32768)},
                                         diff=readiness.Blocked("git_output_cap"))
        with ctx_trunc:
            res_trunc = readiness.measure()
        self.assertEqual(res_trunc["status"], "BLOCKED")
        self.assertIsNone(res_trunc["diff_bytes"])
        self.assertEqual(res_trunc["diff_bytes_at_least"], 131073)
        self.assertEqual(res_trunc["before_after_blob_bytes"], 65536)
        self.assertEqual(res_trunc["max_pair_bytes"], 65536)
        self.assertEqual(res_trunc["snapshot_reason"], "within")
        self.assertEqual(set(res_trunc["blockers"]), {"git_output_cap", "diff_cap"})

        ctx_meta, _ = _mock_git_fixture(trees={"a.py": (readiness.Blocked("git_output_cap"), 10)},
                                        diff=b"x" * 10)
        with ctx_meta:
            res_meta = readiness.measure()
        self.assertEqual(res_meta["status"], "BLOCKED")
        self.assertEqual(res_meta["diff_bytes"], 10)
        self.assertNotIn("diff_bytes_at_least", res_meta)
        self.assertIsNone(res_meta["before_after_blob_bytes"])
        self.assertIsNone(res_meta["max_pair_bytes"])
        self.assertEqual(res_meta["snapshot_reason"], "incomplete")
        self.assertEqual(set(res_meta["blockers"]), {"git_output_cap"})

    def test_coexisting_control_diff_binary_size_and_incomplete(self):
        big_bin = b"GIT binary patch\n" + b"x" * 65536
        ctx1, _ = _mock_git_fixture(
            trees={".github/workflows/ci.yml": (32768, 32768), "app.py": (1, 0)},
            diff=big_bin,
        )
        with ctx1:
            res1 = readiness.measure()
        self.assertEqual(res1["status"], "BLOCKED")
        self.assertEqual(res1["before_after_blob_bytes"], 65537)
        self.assertEqual(res1["max_pair_bytes"], 65536)
        self.assertEqual(res1["snapshot_reason"], "aggregate_only")
        self.assertEqual(set(res1["blockers"]),
                         {"control_path", "diff_cap", "binary_diff", "snapshot_cap"})

        ctx2, calls2 = _mock_git_fixture(names=b".env\0\xff\0",
                                         diff=b"Binary files a and b differ\n" + b"x" * 65536)
        with ctx2:
            res2 = readiness.measure()
        self.assertEqual(res2["status"], "BLOCKED")
        self.assertIsNone(res2["before_after_blob_bytes"])
        self.assertIsNone(res2["max_pair_bytes"])
        self.assertEqual(res2["snapshot_reason"], "incomplete")
        self.assertEqual(set(res2["blockers"]),
                         {"control_path", "invalid_path", "diff_cap", "binary_diff"})
        self.assertEqual(calls2, [])

        ctx3, _ = _mock_git_fixture(
            trees={"config.json": (10, 10), "run.sh": (_ls_entry("run.sh", 10, mode=b"100755"), 10)},
            diff=b"x" * 65537,
        )
        with ctx3:
            res3 = readiness.measure()
        self.assertEqual(res3["status"], "BLOCKED")
        self.assertIsNone(res3["before_after_blob_bytes"])
        self.assertIsNone(res3["max_pair_bytes"])
        self.assertEqual(res3["snapshot_reason"], "incomplete")
        self.assertEqual(set(res3["blockers"]), {"control_path", "diff_cap", "non_regular_blob"})

    def test_malformed_metadata_paths_and_absence(self):
        meta_cases = [
            ("both_absent", {"a.py": (None, None)}, "snapshot_incomplete"),
            ("path_mismatch", {"a.py": (_ls_entry("other.py", 10), 10)}, "snapshot_metadata_invalid"),
            ("neg_size", {"a.py": (_ls_entry("a.py", b"-5"), 10)}, "snapshot_metadata_invalid"),
            ("nondecimal", {"a.py": (_ls_entry("a.py", b"12x"), 10)}, "snapshot_metadata_invalid"),
            ("dash_blob", {"a.py": (_ls_entry("a.py", b"-"), 10)}, "snapshot_metadata_invalid"),
            ("exec_mode", {"a.py": (_ls_entry("a.py", 10, mode=b"100755"), 10)}, "non_regular_blob"),
            ("symlink", {"a.py": (_ls_entry("a.py", 5, mode=b"120000"), 10)}, "non_regular_blob"),
            ("submodule", {"a.py": (_ls_entry("a.py", b"-", mode=b"160000", kind=b"commit"), 10)}, "non_regular_blob"),
            ("no_nul", {"a.py": (_ls_entry("a.py", 10)[:-1], 10)}, "snapshot_metadata_invalid"),
            ("multi_entry", {"a.py": (_ls_entry("a.py", 10) * 2, 10)}, "snapshot_metadata_invalid"),
            ("partial_pair", {"ok.py": (100, 100), "bad.py": (_ls_entry("bad.py", b"bad"), 10)}, "snapshot_metadata_invalid"),
        ]
        for label, trees, blocker in meta_cases:
            with self.subTest(meta=label):
                ctx, _ = _mock_git_fixture(trees=trees)
                with ctx:
                    res = readiness.measure()
                self.assertEqual(res["status"], "BLOCKED")
                self.assertIsNone(res["before_after_blob_bytes"])
                self.assertIsNone(res["max_pair_bytes"])
                self.assertEqual(res["snapshot_reason"], "incomplete")
                self.assertEqual(set(res["blockers"]), {blocker})

        path_cases = [
            ("empty_list", b"", 0, {"empty_diff"}),
            ("truncated", b"a.py", None, {"invalid_path"}),
            ("duplicate", b"a.py\0a.py\0", None, {"invalid_path"}),
            ("abs_path", b"/etc/passwd\0", 1, {"invalid_path"}),
            ("double_slash", b"a//b.py\0", 1, {"invalid_path"}),
            ("bad_utf8", b"\xff\0", 1, {"invalid_path"}),
            ("dotdot", b"../escape.py\0", 1, {"invalid_path", "control_path"}),
        ]
        for label, names, count, blockers in path_cases:
            with self.subTest(paths=label):
                ctx, calls = _mock_git_fixture(names=names)
                with ctx:
                    res = readiness.measure()
                self.assertEqual(res["status"], "BLOCKED")
                self.assertEqual(res["paths"], count)
                self.assertIsNone(res["before_after_blob_bytes"])
                self.assertIsNone(res["max_pair_bytes"])
                self.assertEqual(res["snapshot_reason"], "incomplete")
                self.assertEqual(set(res["blockers"]), blockers)
                self.assertEqual(calls, [])

    def test_exceptions_nonleakage_json_and_authority_unchanged(self):
        policy = {"config_flags_observed": {"enabled": True, "paid_execution_authorized": True}}
        ctx_err, _ = _mock_git_fixture(
            trees={"SECRET_PATH_TOKEN.py": (RuntimeError("SECRET_ERR_TOKEN"), 10)},
            diff=readiness.Blocked("SECRET_ERR_TOKEN"),
        )
        with ctx_err, patch.object(readiness, "policy_observations", return_value=policy):
            result = readiness.readiness()
        payload = json.dumps(result, sort_keys=True)
        for secret in ("SECRET_PATH_TOKEN", "SECRET_ERR_TOKEN", BLOB_OID.decode("ascii")):
            self.assertNotIn(secret, payload)
        self.assertEqual(result["status"], "PENDING_NOT_AUTHORIZED")
        self.assertFalse(result["live_acceptance"])
        self.assertEqual(set(result["stages"].values()), {"PENDING_EXTERNAL_EVIDENCE"})
        local = result["local_diff"]
        self.assertEqual(local["status"], "BLOCKED")
        self.assertIsNone(local["before_after_blob_bytes"])
        self.assertIsNone(local["max_pair_bytes"])
        self.assertEqual(local["snapshot_reason"], "incomplete")
        self.assertEqual(set(local["blockers"]), {"measurement_unknown"})

        ctx_ok, _ = _mock_git_fixture(
            trees={"SECRET_PATH_TOKEN.py": (12, 13)},
            diff=b"SECRET_DIFF_BODY",
        )
        with ctx_ok, patch.object(readiness, "policy_observations", return_value=policy):
            ok = readiness.readiness()
        ok_payload = json.dumps(ok, sort_keys=True)
        for secret in ("SECRET_PATH_TOKEN", "SECRET_DIFF_BODY", BLOB_OID.decode("ascii")):
            self.assertNotIn(secret, ok_payload)
        self.assertEqual(ok["status"], "PENDING_NOT_AUTHORIZED")
        self.assertFalse(ok["live_acceptance"])
        self.assertEqual(ok["local_diff"]["status"], "LOCAL_SIZE_CAPS_ONLY")
        self.assertEqual(ok["local_diff"]["before_after_blob_bytes"], 25)
        self.assertEqual(ok["local_diff"]["max_pair_bytes"], 25)
        self.assertEqual(ok["local_diff"]["snapshot_reason"], "within")


class TestCollectParityRegressions(unittest.TestCase):
    def test_raw_substring_markers_coexistence_cap_empty_and_near_miss(self):
        for raw in (
            b"+GIT binary patch\n", b"-GIT binary patch\n", b" GIT binary patch\n",
            b"+preGIT binary patchsuf\n", b"-xGIT binary patchx\n", b" xGIT binary patchx\n",
            b"GIT binary patch\r\n", b"+secret_xyz\rGIT binary patch\n",
        ):
            ctx, _ = _mock_git_fixture(trees={"a.py": (1, 2)}, diff=raw)
            with ctx:
                res = readiness.measure()
            self.assertEqual((res["status"], res["blockers"], res["diff_bytes"]),
                             ("BLOCKED", ["unsupported_blob"], len(raw)))
            blob = json.dumps(res)
            self.assertNotIn("GIT binary patch", blob)
            self.assertNotIn("secret_xyz", blob)
        for raw, expected in (
            (b"GIT binary patch\n", {"binary_diff"}),
            (b"Binary files a/a.py and b/a.py differ\n", {"binary_diff"}),
            (b"+xGIT binary patchx\nGIT binary patch\n", {"binary_diff", "unsupported_blob"}),
            (b"+GIT binary patch\nBinary files a/a.py and b/a.py differ\n",
             {"binary_diff", "unsupported_blob"}),
            (b"+GIT binary patch\n" + b"x" * 65536, {"diff_cap", "unsupported_blob"}),
            (b"", {"empty_diff"}),
        ):
            ctx, _ = _mock_git_fixture(trees={"a.py": (1, 2)}, diff=raw)
            with ctx:
                res = readiness.measure()
            self.assertEqual((res["status"], res["diff_bytes"]), ("BLOCKED", len(raw)))
            self.assertEqual(set(res["blockers"]), expected)
        for raw in (b"+GIT binary patc\n", b"+git binary patch\n"):
            ctx, _ = _mock_git_fixture(trees={"a.py": (1, 2)}, diff=raw)
            with ctx:
                res = readiness.measure()
            self.assertEqual((res["status"], res["blockers"], res["snapshot_reason"]),
                             ("LOCAL_SIZE_CAPS_ONLY", [], "within"))

    def test_invalid_paths_coexistence_valid_near_miss_and_no_ls_tree(self):
        for bad, expected in (
            ("a\\leak_xyz.py", {"invalid_path"}), ("/abs/leak_xyz.py", {"invalid_path"}),
            ("a//leak_xyz.py", {"invalid_path"}), ("a/leak_xyz/", {"invalid_path"}),
            ("a/./leak_xyz.py", {"invalid_path", "control_path"}),
            ("a/../leak_xyz.py", {"invalid_path", "control_path"}),
            (".git/leak_xyz", {"invalid_path", "control_path"}),
            ("sub/.Git/leak_xyz", {"invalid_path", "control_path"}),
        ):
            ctx, ls_calls = _mock_git_fixture(trees={bad: (1, 2)}, diff=b"+ok\n")
            with ctx:
                res = readiness.measure()
            self.assertEqual((res["status"], ls_calls, res["snapshot_reason"]),
                             ("BLOCKED", [], "incomplete"))
            self.assertEqual(set(res["blockers"]), expected)
            self.assertEqual((res["before_after_blob_bytes"], res["max_pair_bytes"]), (None, None))
            self.assertNotIn("leak_xyz", json.dumps(res))
        for path, status, expected in (
            ("foo.git/ok.py", "LOCAL_SIZE_CAPS_ONLY", []),
            (".gitignore", "BLOCKED", ["control_path"]),
        ):
            ctx, ls_calls = _mock_git_fixture(trees={path: (1, 2)}, diff=b"+ok\n")
            with ctx:
                res = readiness.measure()
            self.assertEqual((res["status"], res["blockers"], res["snapshot_reason"]),
                             (status, expected, "within"))
            self.assertTrue(ls_calls)

    def test_readiness_no_authority_and_no_leakage(self):
        for trees, raw, expected in (
            ({"a.py": (1, 2)}, b"", {"empty_diff"}),
            ({"sub/.Git/leak_xyz": (1, 2)}, b"+secret_xyz GIT binary patch\n",
             {"control_path", "invalid_path", "unsupported_blob"}),
            ({"foo.git/leak_xyz.py": (1, 2)}, b"+GIT binary patc\n", set()),
        ):
            ctx, _ = _mock_git_fixture(trees=trees, diff=raw)
            with ctx, patch.object(readiness, "policy_observations", return_value={}):
                out = readiness.readiness()
            self.assertIs(out["live_acceptance"], False)
            self.assertEqual(out["status"], "PENDING_NOT_AUTHORIZED")
            self.assertEqual(set(out["local_diff"]["blockers"]), expected)
            blob = json.dumps(out)
            self.assertNotIn("secret_xyz", blob)
            self.assertNotIn("leak_xyz", blob)


if __name__ == "__main__":
    unittest.main()
