#!/usr/bin/env python3
"""Offline observations only. No flags, credentials, fetch, writes or authority."""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
MAX_PATHS, MAX_SOURCE, MAX_OUTPUT = 20, 65536, 131072
SHA = re.compile(rb"[0-9a-f]{40}")


class Blocked(ValueError):
    pass


def git(*args, deadline):
    """Fixed local operations only; bound captured bytes and total elapsed time."""
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0"}
    command = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c",
               "core.fsmonitor=false", "-c", "core.attributesFile=/dev/null", *args]
    with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            data = bytearray()
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not poll.select(remaining):
                        raise Blocked("git_deadline")
                    chunk = os.read(proc.stdout.fileno(), min(8192, MAX_OUTPUT + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_OUTPUT:
                        raise Blocked("git_output_cap")
            if proc.wait(timeout=max(0.001, deadline - time.monotonic())):
                raise Blocked("git_failed")
            return bytes(data)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def fixed_file(relative):
    path = ROOT / relative
    current = ROOT
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise Blocked("policy_symlink")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise Blocked("policy_file_cap")
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise Blocked("policy_file_cap")
    return raw


def policy_observations():
    config = json.loads(fixed_file("config/central-review-hub.json"))
    flags = {key: config[key] for key in ("enabled", "paid_execution_authorized")}
    if any(type(value) is not bool for value in flags.values()):
        raise Blocked("policy_shape")
    workflow = fixed_file(".github/workflows/central-review-hub.yml")
    return {"config_flags_observed": flags,
            "workflow_sha256": hashlib.sha256(workflow).hexdigest(),
            "scope": "fixed worktree files; observations confer no authority"}


_saved_dont_write_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    import review_admission
finally:
    sys.dont_write_bytecode = _saved_dont_write_bytecode
    del _saved_dont_write_bytecode

GIT_BLOCKERS = frozenset({"git_deadline", "git_output_cap", "git_failed"})
SNAPSHOT_BLOCKERS = GIT_BLOCKERS | frozenset({
    "non_regular_blob", "snapshot_metadata_invalid", "snapshot_incomplete",
    "measurement_unknown",
})
FIXED_BLOCKERS = SNAPSHOT_BLOCKERS | frozenset({
    "invalid_commit", "invalid_merge_base", "empty_diff", "path_cap",
    "diff_cap", "binary_diff", "unsupported_blob", "snapshot_cap",
    "control_path", "invalid_path",
})
LS_TREE_HEADER = re.compile(
    rb"([0-7]{6}) (blob|tree|commit|tag) ([0-9a-f]{40}) +([0-9]+|-)"
)
MAX_SIZE_DIGITS = 20


def snapshot_reason(total, largest):
    if (type(total) is not int or type(largest) is not int
            or total < 0 or largest < 0 or largest > total):
        return "incomplete"
    if largest > MAX_SOURCE:
        return "pair_over"
    if total > MAX_SOURCE:
        return "aggregate_only"
    return "within"


def _blocked_code(error, allowed):
    if isinstance(error, Blocked) and len(error.args) == 1:
        code = error.args[0]
        if type(code) is str and code in allowed:
            return code
    return "measurement_unknown"


def _add_blocker(report, code):
    fixed = code if type(code) is str and code in FIXED_BLOCKERS else "measurement_unknown"
    if fixed not in report["blockers"]:
        report["blockers"].append(fixed)


def _is_valid_git_path(path):
    if not path or path.startswith("/") or "\\" in path:
        return False
    return all(part.lower() not in ("", ".", "..", ".git") for part in path.split("/"))


def _check_control_paths(report, decoded_paths):
    if not decoded_paths:
        return
    try:
        review_admission.reject_control_paths(decoded_paths)
    except Exception as error:
        code = review_admission.source_reason(error)
        _add_blocker(report, code if code == "control_path" else "measurement_unknown")


def _parse_name_list(names, report):
    if not isinstance(names, bytes):
        _add_blocker(report, "invalid_path")
        return None
    if names == b"":
        report["paths"] = 0
        _add_blocker(report, "empty_diff")
        return None
    truncated = not names.endswith(b"\0")
    raw_paths = (names[:-1] if not truncated else names).split(b"\0")
    has_empty = any(raw == b"" for raw in raw_paths)
    non_empty = [raw for raw in raw_paths if raw]
    has_dup = len(set(non_empty)) != len(non_empty)
    decoded_for_control = []
    valid_paths = []
    all_valid = not truncated and not has_empty and not has_dup
    for raw in non_empty:
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            all_valid = False
            continue
        decoded_for_control.append(text)
        if _is_valid_git_path(text):
            valid_paths.append(text)
        else:
            all_valid = False
    _check_control_paths(report, decoded_for_control)
    if not truncated and not has_empty and not has_dup:
        report["paths"] = len(raw_paths)
    if not all_valid:
        _add_blocker(report, "invalid_path")
    if len(set(non_empty)) > MAX_PATHS:
        _add_blocker(report, "path_cap")
        return None
    return valid_paths if all_valid else None


def _ls_tree_size(ref, path, deadline):
    try:
        entry = git("ls-tree", "-l", "-z", ref, "--", ":(literal)" + path, deadline=deadline)
    except Exception as error:
        raise Blocked(_blocked_code(error, GIT_BLOCKERS)) from None
    if not isinstance(entry, bytes):
        raise Blocked("snapshot_metadata_invalid")
    if entry == b"":
        return None
    if not entry.endswith(b"\0") or entry.count(b"\0") != 1:
        raise Blocked("snapshot_metadata_invalid")
    record = entry[:-1]
    if b"\t" not in record:
        raise Blocked("snapshot_metadata_invalid")
    header, raw_name = record.split(b"\t", 1)
    if raw_name != path.encode("utf-8"):
        raise Blocked("snapshot_metadata_invalid")
    match = LS_TREE_HEADER.fullmatch(header)
    if not match:
        raise Blocked("snapshot_metadata_invalid")
    mode, obj_type, _oid, size_raw = match.groups()
    if mode != b"100644" or obj_type != b"blob":
        raise Blocked("non_regular_blob")
    if size_raw == b"-" or len(size_raw) > MAX_SIZE_DIGITS:
        raise Blocked("snapshot_metadata_invalid")
    return int(size_raw)


def measure():
    deadline = time.monotonic() + 30
    report = {"status": "BLOCKED", "blockers": [], "diff_bytes": None,
              "paths": None, "before_after_blob_bytes": None,
              "max_pair_bytes": None, "snapshot_reason": "incomplete",
              "caps": {"paths": MAX_PATHS, "diff_bytes": MAX_SOURCE,
                       "before_after_blob_bytes": MAX_SOURCE},
              "scope": "local origin/main merge-base to HEAD; uncommitted edits excluded"}
    try:
        refs = []
        for ref in ("refs/remotes/origin/main", "HEAD"):
            try:
                raw_ref = git("rev-parse", "--verify", ref + "^{commit}", deadline=deadline)
            except Exception as error:
                raise Blocked(_blocked_code(error, GIT_BLOCKERS)) from None
            if not isinstance(raw_ref, bytes):
                raise Blocked("invalid_commit")
            value = raw_ref.strip()
            if not SHA.fullmatch(value):
                raise Blocked("invalid_commit")
            refs.append(value.decode("ascii"))
        try:
            raw_base = git("merge-base", *refs, deadline=deadline)
        except Exception as error:
            raise Blocked(_blocked_code(error, GIT_BLOCKERS)) from None
        if not isinstance(raw_base, bytes):
            raise Blocked("invalid_merge_base")
        base = raw_base.strip()
        if not SHA.fullmatch(base):
            raise Blocked("invalid_merge_base")
        base, head = base.decode("ascii"), refs[1]
        report.update(origin_main=refs[0], base=base, head=head)
    except Exception as error:
        _add_blocker(report, _blocked_code(error, FIXED_BLOCKERS))
        return report

    measurable_paths = None
    try:
        names = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                    "--name-only", "-z", base, head, "--", deadline=deadline)
    except Exception as error:
        _add_blocker(report, _blocked_code(error, GIT_BLOCKERS))
    else:
        measurable_paths = _parse_name_list(names, report)

    # Retain oversized-input blockers even when another measurement fails.
    try:
        diff = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                   "--binary", base, head, "--", deadline=deadline)
        if not isinstance(diff, bytes):
            raise Blocked("measurement_unknown")
        report["diff_bytes"] = len(diff)
        if not diff:
            _add_blocker(report, "empty_diff")
        if len(diff) > MAX_SOURCE:
            _add_blocker(report, "diff_cap")
        lines = diff.split(b"\n")
        if any(line == b"GIT binary patch" or line.startswith(b"Binary files ")
               for line in lines):
            _add_blocker(report, "binary_diff")
        if any(b"GIT binary patch" in line and line != b"GIT binary patch"
               for line in lines):
            _add_blocker(report, "unsupported_blob")
    except Exception as error:
        code = _blocked_code(error, GIT_BLOCKERS)
        _add_blocker(report, code)
        if code == "git_output_cap":
            report["diff_bytes_at_least"] = MAX_OUTPUT + 1
            _add_blocker(report, "diff_cap")

    if measurable_paths is not None:
        try:
            total = 0
            largest = 0
            for path in measurable_paths:
                before = _ls_tree_size(base, path, deadline)
                after = _ls_tree_size(head, path, deadline)
                if before is None and after is None:
                    raise Blocked("snapshot_incomplete")
                pair = (0 if before is None else before) + (0 if after is None else after)
                total += pair
                if pair > largest:
                    largest = pair
            reason = snapshot_reason(total, largest)
            if reason == "incomplete":
                raise Blocked("snapshot_incomplete")
            report["before_after_blob_bytes"] = total
            report["max_pair_bytes"] = largest
            report["snapshot_reason"] = reason
            if total > MAX_SOURCE:
                _add_blocker(report, "snapshot_cap")
        except Exception as error:
            report["before_after_blob_bytes"] = None
            report["max_pair_bytes"] = None
            report["snapshot_reason"] = "incomplete"
            _add_blocker(report, _blocked_code(error, SNAPSHOT_BLOCKERS))

    # No source extraction, exclusion or policy substitution is attempted.
    if report["snapshot_reason"] == "incomplete":
        report["before_after_blob_bytes"] = None
        report["max_pair_bytes"] = None
        if not report["blockers"]:
            _add_blocker(report, "snapshot_incomplete")
    elif not report["blockers"]:
        report["status"] = "LOCAL_SIZE_CAPS_ONLY"
    return report


def readiness():
    result = {"status": "PENDING_NOT_AUTHORIZED", "live_acceptance": False,
              "stages": {stage: "PENDING_EXTERNAL_EVIDENCE" for stage in (
                  "human_merge", "new_paid_allowance", "fresh_real_pr_check_ledger_acceptance",
                  "runtime_enable")}, "local_diff": measure()}
    try:
        result["policy_observations"] = policy_observations()
    except (Blocked, OSError, ValueError, KeyError, TypeError):
        result["policy_observations"] = {"status": "BLOCKED_OR_UNKNOWN"}
    return result


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("No caller flags accepted; local evidence cannot authorize execution.")
    print(json.dumps(readiness(), indent=2, sort_keys=True))
