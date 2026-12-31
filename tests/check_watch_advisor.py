import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "watch_advisor.py"
SECRET = "PRIVATE-SENTINEL-93"
LIMIT = 256 * 1024
VALUES = {"claude-week": 60, "claude-session": 75, "codex-week": 70, "codex-short": 90,
          "antigravity-gemini-week": 80, "antigravity-gemini-short": 85}


def stamp(offset):
    moment = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def rows(**changes):
    """Healthy rows; changes use underscores in IDs, None drops a row, ... drops a field."""
    result = []
    for key, value in VALUES.items():
        change = changes.get(key.replace("-", "_"), {})
        if change is not None:
            row = {"id": key, "kind": "quota", "direction": "remaining", "value": value,
                   "observed": stamp(-60), "reset": None, **change}
            result.append({k: v for k, v in row.items() if v is not ...})
    return result


def export(items, **extra):
    return json.dumps({"version": 1, "items": items, **extra}).encode()


def policy(**changes):
    return json.dumps({"allowed": ["claude", "codex"], "builder": "claude", "quota": [], "events": [], **changes}).encode()


def run(raw, policy_raw=None):
    with tempfile.TemporaryDirectory() as folder:
        command = [sys.executable, "-IB", str(SCRIPT)]
        if policy_raw is not None:
            path = Path(folder) / "policy.json"
            path.write_bytes(policy_raw)
            command += ["--policy", str(path)]
        return subprocess.run(command, input=raw, capture_output=True, timeout=20)


class WatchAdvisorTest(unittest.TestCase):
    def advise(self, raw, policy_raw=None):
        done = run(raw, policy_raw)
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertNotIn(SECRET.encode(), done.stdout)
        return json.loads(done.stdout)

    def test_fractional_utc_and_offset_windows(self):
        moment = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=60)
        layout = "%Y-%m-%dT%H:%M:%S"
        utc = moment.strftime(layout) + ".0Z"
        offset = moment.astimezone(timezone(timedelta(hours=9))).strftime(layout) + ".00000+09:00"
        raw = export(rows(claude_week={"value": 64, "observed": utc},
                          claude_session={"value": 41, "observed": offset}))
        claude = self.advise(raw)["providers"]["claude"]
        self.assertEqual((claude["status"], claude["remaining"]), ("ok", 41))

    def test_maps_exact_pairs_with_reviewer_and_totals(self):
        items = rows(claude_session={"direction": "used", "value": 25, "reset": stamp(7200), "note": SECRET},
                     codex_week={"direction": "used", "value": 30, "name": SECRET, "cost": 1.25, "tokens": 9},
                     antigravity_gemini_short={"value": 15, "source": SECRET})
        decoy = {"id": "openrouter-credit", "kind": "balance", "value": 12.34, "currency": "USD", "note": SECRET}
        items += [decoy, decoy, {**items[0], "id": "claude-opus-week", "value": 0}]
        events = [{"id": "r1", "task": "demo", "provider": "claude", "input": 3, "output": 2},
                  {"id": "r2", "task": "demo", "provider": "codex", "input": 4, "output": 3}]
        rules = policy(allowed=["claude", "codex", "gemini"], events=events)
        self.assertEqual(self.advise(export(items, account=SECRET), rules), {
            "providers": {"claude": {"status": "ok", "remaining": 60}, "codex": {"status": "ok", "remaining": 70},
                          "gemini": {"status": "low", "remaining": 15}},
            "tasks": {"demo": {"claude": {"input": 3, "output": 2, "total": 5},
                               "codex": {"input": 4, "output": 3, "total": 7}}},
            "develop": "claude", "review": "codex", "auto_switch": False, "paid": False})

    def test_export_cannot_grant_permission(self):
        grant = json.loads(policy(events=[{"id": "r", "task": SECRET, "provider": "claude", "input": 3, "output": 2}]))
        result = self.advise(export(rows(claude_week=grant), policy=grant, auto_switch=True, paid=True, **grant))
        self.assertEqual(result["providers"]["claude"], {"status": "ok", "remaining": 60})
        self.assertEqual({k: v for k, v in result.items() if k != "providers"},
                         {"tasks": {}, "develop": None, "review": None, "auto_switch": False, "paid": False})

    def test_unusable_windows_and_low_quota_are_not_eligible(self):
        unknown = [None, {"kind": "balance"}, {"direction": "up"}, {"observed": stamp(-60)[:-1]}]
        unknown += [{"value": bad} for bad in (..., None, True, 60.5, "60", -1, 101)]
        unknown += [{"observed": bad} for bad in (..., None, "garbage")]
        unknown += [{"reset": bad} for bad in ("garbage", stamp(-60), stamp(7200)[:-1])]
        cases = [({window: bad}, "unknown", None) for bad in unknown for window in ("claude_week", "claude_session")]
        old, future = {"observed": stamp(-3700)}, {"observed": stamp(600)}
        cases += [({window: bad}, "stale", None) for bad in (old, future) for window in ("claude_week", "claude_session")]
        cases += [({"claude_week": old, "claude_session": future}, "stale", None)]
        cases += [({"claude_week": {"value": n}}, "low", n) for n in (1, 20)]
        cases += [({"claude_session": {"direction": "used", "value": 100}}, "exhausted", 0)]
        for changes, status, remaining in cases:
            with self.subTest(changes=changes):
                result = self.advise(export(rows(**changes)), policy())
                self.assertEqual(result["providers"]["claude"], {"status": status, "remaining": remaining})
                self.assertEqual(result["providers"]["codex"], {"status": "ok", "remaining": 70})
                self.assertIsNone(result["develop"])
                self.assertNotEqual(result["review"], "claude")
        result = self.advise(export(rows(claude_week={"value": 21}, codex_short={"value": 20})), policy())
        self.assertEqual((result["develop"], result["review"]), ("claude", None))

    def test_invalid_input_has_fixed_private_error(self):
        good = export(rows(), note=SECRET)
        self.advise(good.ljust(LIMIT), policy())
        cases = [(raw, None) for raw in (
            good.ljust(LIMIT + 1), b"", b"[]", b"\xff", SECRET.encode(), b'{"items":[]}', b'{"version":1,"items":{}}',
            b'{"version":1,"version":1,"items":[]}', b'{"version":1,"items":[],"m":{"%b":1,"%b":2}}' % ((SECRET.encode(),) * 2),
            export(rows() + rows()[:1]), *(json.dumps(
                {"version": v, "items": rows(), "note": SECRET}).encode() for v in (True, 2, "1", None)))]
        cases += [(good, raw) for raw in (
            policy(quota=[{"provider": "claude", "remaining": 99, "note": SECRET}]), policy(allowed=[SECRET]),
            b"[]", b"\xff", SECRET.encode(), policy()[:-1] + b',"builder":"codex"}')]
        for raw, rules in cases:
            with self.subTest(raw=raw[:60], rules=rules):
                done = run(raw, rules)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (2, b"", b"invalid snapshot\n"))


if __name__ == "__main__":
    unittest.main()
