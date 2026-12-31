#!/usr/bin/env python3
"""Offline usage advisor: JSON snapshot on stdin, JSON advice on stdout.

Usage: python3 -I -B tools/usage_advisor.py < snapshot.json

Advisory only: no files, network, dispatch, credentials or pricing.
Any invalid input exits 2 with a fixed message that never echoes data.
"""
import json
import re
import sys
import time

PROVIDERS = ("claude", "codex", "gemini")
MAX_BYTES = 256 * 1024
MAX_INT = 2**64 - 1
MAX_AGE = 3600
LOW_PERCENT = 20
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def require(condition):
    if not condition:
        raise ValueError("invalid")


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def reject_number(_text):
    raise ValueError("invalid")


def check_fields(value, *fields):
    require(type(value) is dict and set(value) == set(fields))


def check_label(value):
    require(type(value) is str and LABEL.fullmatch(value))


def check_int(value, maximum=MAX_INT):
    require(type(value) is int and 0 <= value <= maximum)


def load(raw):
    """Parse and fully validate a snapshot, raising ValueError if invalid."""
    require(len(raw) <= MAX_BYTES)
    data = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_float=reject_number,
        parse_constant=reject_number,
    )
    check_fields(data, "allowed", "builder", "quota", "events")
    allowed = data["allowed"]
    require(type(allowed) is list and all(p in PROVIDERS for p in allowed))
    require(len(set(allowed)) == len(allowed))
    require(data["builder"] is None or data["builder"] in PROVIDERS)

    require(type(data["quota"]) is list)
    seen = set()
    for entry in data["quota"]:
        check_fields(entry, "provider", "observed", "windows")
        require(entry["provider"] in PROVIDERS and entry["provider"] not in seen)
        seen.add(entry["provider"])
        check_int(entry["observed"])
        require(type(entry["windows"]) is dict and entry["windows"])
        for name, percent in entry["windows"].items():
            check_label(name)
            check_int(percent, 100)

    require(type(data["events"]) is list)
    seen = set()
    for event in data["events"]:
        check_fields(event, "id", "task", "provider", "input", "output")
        check_label(event["id"])
        check_label(event["task"])
        require(event["id"] not in seen and event["provider"] in PROVIDERS)
        seen.add(event["id"])
        check_int(event["input"])
        check_int(event["output"])
    return data


def quota_status(entry, now):
    if entry is None:
        return {"remaining": None, "status": "unknown"}
    if not 0 <= now - entry["observed"] <= MAX_AGE:
        return {"remaining": None, "status": "stale"}
    remaining = min(entry["windows"].values())
    if remaining == 0:
        status = "exhausted"
    else:
        status = "low" if remaining <= LOW_PERCENT else "ok"
    return {"remaining": remaining, "status": status}


def advise(data, now):
    quota = {entry["provider"]: entry for entry in data["quota"]}
    providers = {p: quota_status(quota.get(p), now) for p in PROVIDERS}

    tasks = {}
    for event in data["events"]:
        usage = tasks.setdefault(event["task"], {}).setdefault(
            event["provider"], {"input": 0, "output": 0, "total": 0})
        usage["input"] += event["input"]
        usage["output"] += event["output"]
        usage["total"] += event["input"] + event["output"]

    eligible = [p for p in data["allowed"] if providers[p]["status"] == "ok"]

    def best(excluded=None):
        # max() keeps the first maximum, so ties follow allowed order.
        return max((p for p in eligible if p != excluded),
                   key=lambda p: providers[p]["remaining"], default=None)

    builder = data["builder"]
    if builder is None:
        develop = builder = best()
    else:
        develop = builder if builder in eligible else None
    return {"providers": providers, "tasks": tasks, "develop": develop,
            "review": best(builder), "auto_switch": False, "paid": False}


def main():
    try:
        data = load(sys.stdin.buffer.read(MAX_BYTES + 1))
    except (ValueError, RecursionError):
        sys.stderr.write("invalid snapshot\n")
        return 2
    print(json.dumps(advise(data, int(time.time())), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
