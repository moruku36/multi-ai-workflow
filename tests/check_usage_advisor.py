import json
import subprocess
import sys
import time
import unittest
from itertools import permutations
from pathlib import Path

CLI = Path(__file__).resolve().parent.parent / "tools" / "usage_advisor.py"
LIMIT = 256 * 1024
SECRET = "***"


def quota(provider, age=0, **windows):
    return {"provider": provider, "observed": int(time.time()) - age, "windows": windows}


def event(id="r1", task="task1", provider="claude", input=12, output=3, **extra):
    return {"id": id, "task": task, "provider": provider, "input": input, "output": output, **extra}


def snapshot(**changes):
    base = {"allowed": ["claude", "codex", "gemini"], "builder": "claude",
            "quota": [quota("claude", session=45, week=80)], "events": [event()]}
    return {**base, **changes}


def run(raw):
    return subprocess.run([sys.executable, "-I", "-B", str(CLI)], input=raw, capture_output=True, timeout=10)


class UsageAdvisorTest(unittest.TestCase):
    def advise(self, **changes):
        done = run(json.dumps(snapshot(**changes)).encode())
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        out = json.loads(done.stdout)
        self.assertIs(out["auto_switch"], False)
        self.assertIs(out["paid"], False)
        return out

    def test_aggregation_and_picks(self):
        quotas = [quota("claude", session=45, week=80), quota("codex", week=70), quota("gemini", day=90, week=60)]
        events = [event(), event("r2", input=8, output=2), event("r3", provider="codex", input=5, output=1),
                  event("r4", "task2", "gemini", 7, 0)]
        for builder, develop, review in (("claude", "claude", "codex"), ("codex", "codex", "gemini"),
                                         (None, "codex", "gemini")):
            with self.subTest(builder=builder):
                self.assertEqual(self.advise(builder=builder, quota=quotas, events=events), {
                    "providers": {"claude": {"remaining": 45, "status": "ok"},
                                  "codex": {"remaining": 70, "status": "ok"},
                                  "gemini": {"remaining": 60, "status": "ok"}},
                    "tasks": {"task1": {"claude": {"input": 20, "output": 5, "total": 25},
                                        "codex": {"input": 5, "output": 1, "total": 6}},
                              "task2": {"gemini": {"input": 7, "output": 0, "total": 7}}},
                    "develop": develop, "review": review, "auto_switch": False, "paid": False})

    def test_warnings_never_switch_builder(self):
        cases = ((21, 0, 21, "ok"), (20, 0, 20, "low"), (1, 0, 1, "low"), (0, 0, 0, "exhausted"),
                 (90, 3500, 90, "ok"), (90, 3700, None, "stale"), (90, -600, None, "stale"),
                 (None, 0, None, "unknown"))
        for percent, age, remaining, status in cases:
            claude = [] if percent is None else [quota("claude", age, session=percent, week=100)]
            usable = "claude" if status == "ok" else None
            with self.subTest(percent=percent, age=age):
                out = self.advise(quota=claude + [quota("codex", week=95)])
                self.assertEqual(out["providers"]["claude"], {"remaining": remaining, "status": status})
                self.assertEqual(out["providers"]["gemini"], {"remaining": None, "status": "unknown"})
                self.assertEqual((out["develop"], out["review"]), (usable, "codex"))
                out = self.advise(builder=None, quota=claude + [quota("codex", week=95)])
                self.assertEqual((out["develop"], out["review"]), ("codex", usable))

    def test_ties_and_allowed_restriction(self):
        tied = [quota(name, week=50) for name in ("claude", "codex", "gemini")]
        for allowed in permutations(("claude", "codex", "gemini")):
            with self.subTest(allowed=allowed):
                out = self.advise(allowed=allowed, builder=None, quota=tied)
                self.assertEqual((out["develop"], out["review"]), allowed[:2])
                out = self.advise(allowed=allowed, builder=allowed[1], quota=tied)
                self.assertEqual((out["develop"], out["review"]), (allowed[1], allowed[0]))
        best_claude = [quota("claude", week=99), quota("codex", week=50), quota("gemini", week=60)]
        for allowed, picks in ((["codex", "gemini"], ("gemini", "codex")), (["codex"], ("codex", None))):
            with self.subTest(allowed=allowed):
                out = self.advise(allowed=allowed, builder=None, quota=best_claude)
                self.assertEqual((out["develop"], out["review"]), picks)
                self.assertEqual(out["providers"]["claude"], {"remaining": 99, "status": "ok"})

    def test_invalid_input_is_rejected_without_leaks(self):
        good = json.dumps(snapshot()).encode()
        self.assertEqual(run(good.ljust(LIMIT)).returncode, 0)
        missing = snapshot()
        del missing["events"]
        q = quota("claude", week=80)
        bad = [missing, [], snapshot(api_key=SECRET), snapshot(allowed=["claude", "claude"]),
               snapshot(allowed=["claude", SECRET]), snapshot(allowed="claude"), snapshot(builder=SECRET),
               snapshot(builder=True), snapshot(quota=[q, q]), snapshot(quota=[{**q, "token": SECRET}]),
               snapshot(quota=[{**q, "observed": SECRET}]), snapshot(quota=[{**q, "observed": True}]),
               snapshot(quota=[{**q, "windows": {}}]), snapshot(quota=[{**q, "windows": {SECRET + " \n": 5}}]),
               snapshot(events=[event(), event(task="task2")]), snapshot(events=[event(prompt=SECRET)]),
               snapshot(events=[event(provider=SECRET)]), snapshot(events=[event(id=SECRET + "\n")]),
               snapshot(events=[event(task="../" + SECRET + " é")])]
        bad += [snapshot(quota=[quota("claude", week=v)]) for v in (101, -1, True, 45.0, "45", None)]
        bad += [snapshot(events=[event(**{k: v})]) for k in ("input", "output") for v in (-1, True, 1.0, SECRET)]
        raws = [json.dumps(item).encode() for item in bad]
        raws += [b"", b"{" + SECRET.encode(), b"\xff" + good, good + b"{}", b"[" * 100000, good.ljust(LIMIT + 1)]
        for old, new in ((b'"builder": "claude"', b'"builder": "claude", "builder": "claude"'),
                         (b'"week": 80', b'"week": 80, "week": 80'), (b'"input": 12', b'"input": NaN'),
                         (b'"input": 12', b'"input": Infinity')):
            self.assertIn(old, good)
            raws.append(good.replace(old, new))
        for number, raw in enumerate(raws):
            with self.subTest(number=number, raw=raw[:200]):
                done = run(raw)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (2, b"", b"invalid snapshot\n"))


if __name__ == "__main__":
    unittest.main()
