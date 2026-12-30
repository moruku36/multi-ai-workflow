#!/usr/bin/env python3
"""Bind supplied pipeline records to a dual_review.prepare run; read-only, never approves.

Checks that the records agree with each other and with externally saved digests. It does not
verify the proof, the tests or who reviewed. Parent directories are trusted operator input.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

MAX_JSON, MAX_DIFF, MAX_RECEIPT = 1048576, 65536, 4096
SKILL = "c1c8a8c1471069fb0e188eeaff69b8e8db6564a8"  # Same pin as dual_review.verify_skill.
PLAN_KEYS = {"schema_version", "target", "base_sha", "head_sha", "diff_sha256", "paths",
             "skill_revision", "lanes", "review_quality_accepted", "merge_authorized"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def require(condition):
    if not condition:
        raise ValueError("rejected")


def read(path, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(path, flags)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode))
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
    finally:
        os.close(fd)
    require(0 < len(data) <= limit)
    return data, hashlib.sha256(data).hexdigest()


def unique(pairs):
    require(len(dict(pairs)) == len(pairs))
    return dict(pairs)


def finite(text):
    value = float(text)
    require(math.isfinite(value))
    return value


def parse(data):
    # parse_constant only sees NaN and the infinities; finite() rejects them too.
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                      parse_float=finite, parse_constant=finite)


def same(left, right):
    """Equality that keeps true, 1 and 1.0 apart, at any depth."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def require_fields(value, **expected):
    """Named fields must match exactly; real records may carry more."""
    require(type(value) is dict)
    require(all(key in value and same(value[key], want) for key, want in expected.items()))


def require_plan(plan, binding):
    require_fields(plan, schema_version="1.0", skill_revision=SKILL,
                   lanes={"alibaba": "PENDING", "cloudflare": "PENDING"},
                   review_quality_accepted=False, merge_authorized=False, **binding)
    require(set(plan) == PLAN_KEYS)
    require(type(plan["target"]) is str and plan["target"])  # Recorded only, never opened.
    paths = plan["paths"]
    require(type(paths) is list and paths and all(type(p) is str and p for p in paths))


def require_inspect(record, head, action):
    require_fields(record, status="inspect", action=action, permission="unknown", revision=head)
    compass = record["compass"]
    require_fields(compass, exit_code=1)
    require_fields(compass["input"], revision=head, permission="unknown")
    require_fields(compass["output"]["workflow"], kind="inspect")


def bind(args):
    require(all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (args.base, args.head)))
    require(args.base != args.head)
    require(all(re.fullmatch("[0-9a-f]{64}", digest)
                for digest in (args.diff_sha256, args.digest, args.decision_digest)))
    # Each file is read once; its digest and its content come from the same bytes.
    plan, _ = read(args.run / "plan.json", MAX_JSON)
    _, diff_digest = read(args.run / "change.diff", MAX_DIFF)
    evidence, evidence_digest = read(args.out / "evidence.json", MAX_JSON)
    decision, decision_digest = read(args.out / "decision.json", MAX_JSON)
    receipt, receipt_digest = read(args.receipt, MAX_RECEIPT)
    require((diff_digest, evidence_digest, decision_digest)
            == (args.diff_sha256, args.digest, args.decision_digest))

    binding = {"base_sha": args.base, "head_sha": args.head, "diff_sha256": diff_digest}
    require_plan(parse(plan), binding)

    evidence = parse(evidence)
    require_inspect(evidence, args.head, "request independent review")
    limit, tests = evidence["limit"], evidence["tests"]
    require(type(tests) is dict and type(limit) is int and type(tests["count"]) is int)
    require(1 <= tests["count"] <= limit <= 10)
    require_fields(tests, passed=tests["count"], failed=0, skipped=0, exit_code=0)
    require_fields(evidence["proof"], exit_code=0)
    require(re.fullmatch(r'4\.[0-9A-Za-z.\-]+', evidence['proof']['lean_version']))

    passing = {"revision": args.head, "provider": "antigravity", "model": "gemini-4-neon-high",
               "independent": True, "status": "pass", "axioms": "pass", "match": "pass",
               "negative": "pass"}
    require(same(parse(receipt), passing))
    decision = parse(decision)
    require_inspect(decision, args.head, "human decision")
    require_fields(decision, evidence_sha256=evidence_digest, receipt_sha256=receipt_digest,
                   receipt=passing)
    return {"status": "BOUND_NOT_ACCEPTED", **binding, "evidence_sha256": evidence_digest,
            "decision_sha256": decision_digest, "independence": "NOT_VERIFIED",
            "review_quality_accepted": False, "merge_authorized": False}


def main():
    parser = Parser(description=__doc__, add_help=False, allow_abbrev=False)
    for name in ("--run", "--out", "--receipt"):
        parser.add_argument(name, required=True, type=Path)
    for name in ("--base", "--head", "--diff-sha256", "--digest", "--decision-digest"):
        parser.add_argument(name, required=True)
    try:
        report, code = bind(parser.parse_args()), 1  # Bound is still not approved.
    except Exception:
        report, code = {"status": "REJECTED", "review_quality_accepted": False,
                        "merge_authorized": False}, 2
    print(json.dumps(report))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
