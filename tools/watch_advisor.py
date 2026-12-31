#!/usr/bin/env python3
"""Offline usage advice from a Watch export v1 on stdin; never echoes its content."""

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from usage_advisor import (  # noqa: E402
    MAX_BYTES,
    advise,
    load,
    reject_number,
    require,
    unique_object,
)

PAIRS = {
    "claude": ("claude-week", "claude-session"),
    "codex": ("codex-week", "codex-short"),
    "gemini": ("antigravity-gemini-week", "antigravity-gemini-short"),
}
KNOWN_IDS = {item_id for pair in PAIRS.values() for item_id in pair}
SECOND = timedelta(seconds=1)
TIMESTAMP = re.compile(
    r"(?P<datetime>[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])(?:\.(?P<fraction>[0-9]+))?"
    r"(?P<zone>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def parse_time(text):
    """Return an aware UTC datetime, or None when the timestamp is invalid."""
    if not isinstance(text, str):
        return None
    match = TIMESTAMP.fullmatch(text)
    if not match:
        return None
    # Before Python 3.11, fromisoformat rejects "Z" and fractions that are not
    # exactly 3 or 6 digits, so normalize both; extra digits are truncated, as
    # newer versions do.
    fraction = match.group("fraction")
    zone = match.group("zone")
    normalized = match.group("datetime")
    if fraction is not None:
        normalized += "." + fraction[:6].ljust(6, "0")
    normalized += "+00:00" if zone == "Z" else zone
    try:
        return datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def read_items(raw):
    """Validate the export and return only the recognized rows, keyed by ID."""
    require(len(raw) <= MAX_BYTES)
    export = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_number,
    )
    require(isinstance(export, dict))
    require(type(export.get("version")) is int and export["version"] == 1)
    require(isinstance(export.get("items"), list))
    rows = {}
    for item in export["items"]:
        require(isinstance(item, dict))
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id in KNOWN_IDS:
            require(item_id not in rows)
            rows[item_id] = item
    return rows


def read_window(row, now):
    """Return (remaining percent, observed time), or None when unusable."""
    if row is None or row.get("kind") != "quota":
        return None
    value, direction = row.get("value"), row.get("direction")
    if type(value) is not int or not 0 <= value <= 100:
        return None
    if direction not in ("remaining", "used"):
        return None
    observed = parse_time(row.get("observed"))
    if observed is None:
        return None
    if row.get("reset") is not None:
        reset = parse_time(row["reset"])
        if reset is None or reset <= now:
            return None
    return (100 - value if direction == "used" else value), observed


def age_seconds(times, now):
    """Whole-second age of the worst observation, rounded away from fresh."""
    newest = max(times)
    if newest > now:
        return (now - newest) // SECOND
    return -((min(times) - now) // SECOND)


def build_quota(rows, now):
    """Build advisor quota entries; incomplete providers are left out (unknown)."""
    quota = []
    for provider, pair in PAIRS.items():
        windows = {item_id: read_window(rows.get(item_id), now) for item_id in pair}
        if None in windows.values():
            continue
        age = age_seconds([observed for _, observed in windows.values()], now)
        quota.append({
            "provider": provider,
            "observed": int(now.timestamp()) - age,
            "windows": {item_id: left for item_id, (left, _) in windows.items()},
        })
    return quota


def read_policy(args):
    """Load the optional local policy; it may not supply quota itself."""
    if not args:
        return {"allowed": [], "builder": None, "quota": [], "events": []}
    require(len(args) == 2 and args[0] == "--policy")
    with open(args[1], "rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES)
    policy = load(raw)
    require(policy.get("quota") == [])
    return policy


def main(args):
    try:
        data = read_policy(args)
        rows = read_items(sys.stdin.buffer.read(MAX_BYTES + 1))
        now = datetime.now(timezone.utc)
        data["quota"] = build_quota(rows, now)
        output = json.dumps(advise(data, int(now.timestamp())))
    except Exception:  # Fixed message: details could expose private input.
        sys.stderr.write("invalid snapshot\n")
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
