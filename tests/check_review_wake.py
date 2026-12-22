import contextlib
import dataclasses
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import check_central_review_hub as c
import check_review_webhook_ingress as w
import review_intake_bridge as b
import review_wake as rw
import review_webhook_ingress as i

LABELS = "ORDSPUCXBFLM"
EXPECTED = ["O 1110", "R 1110", "D 1000", "S 1000", "P 1000", "U 0000",
            "C 0000", "X 0000", "B 0000", "F 0001", "L 0001", "M 0001"]


def _event(binding, action):
    raw = w._make_payload(binding, pr_number=1, action=action, base_sha=c.BASE, head_sha=c.HEAD)
    return dict(event="pull_request", delivery_id=str(uuid.uuid4()),
                signature=w._sign(raw, w.FAKE_SECRET), raw_body=raw, secret=w.FAKE_SECRET)


def _setup(tmp, enabled, label=""):
    h = c.Harness(unittest.TestCase())
    binding = i.RepositoryBinding(42, 1, c.TARGET)
    store = i.ReviewWebhookIngress(Path(tmp) / "x.db", binding)
    if label == "D":
        h.memory.pulls[c.TARGET] = [c.pull(number=1, head=c.HEAD, draft=True)]
    if label == "S":
        h.memory.pulls[c.TARGET] = [c.pull(number=1, head="c" * 40, draft=False)]
    wake = rw.LocalWake(store, h.controller().config, dict(c.ENV), api=h.api, sources=h.sources,
                        lanes=h.lanes, preflight=h.preflight, now=lambda: c.NOW, enabled=enabled)
    return h, binding, store, wake


def measure(label, neg=False, tc=None):
    tc = tc or unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as st:
        h, binding, store, wake = _setup(tmp, label != "X", label)
        runs, orig_run = [0], b.OfflineIntake.run

        def counted(self, environ):
            runs[0] += 1
            return orig_run(self, environ)

        st.enter_context(mock.patch.object(b.OfflineIntake, "run", counted))
        e = _event(binding, {"R": "ready_for_review", "C": "closed"}.get(label, "opened"))
        if label == "B":
            s = e["signature"]
            e["signature"] = s[:-1] + ("1" if s[-1] == "0" else "0")
        if label == "P":
            tc.assertEqual(wake.poll(), "complete")
        if label == "U":
            tc.assertEqual(wake.receive(e), "complete")
        if label == "M":
            store.ingest_webhook(**_event(binding, "opened"))
            get = store.get_observation

            def hidden(*a, **k):
                o = get(*a, **k)
                return o and dataclasses.replace(
                    o, delivery_ids=tuple(x for x in o.delivery_ids if x != e["delivery_id"]))

            st.enter_context(mock.patch.object(store, "get_observation", hidden))
            if neg:
                st.enter_context(mock.patch.object(rw, "_has_delivery", lambda obs, d: True))
        if label in ("F", "L"):
            ingest = store.ingest_webhook

            def broken(**kw):
                if label == "L":
                    ingest(**kw)
                raise i.PersistenceError("unknown")

            st.enter_context(mock.patch.object(store, "ingest_webhook", broken))
        tc.assertFalse(wake.stopped)
        base = (runs[0], len(h.ledger()), len(h.receipts()), h.sources.call_count, h.lanes.call_count)
        wake.receive(e)
        d = (runs[0] - base[0], len(h.ledger()) - base[1], len(h.receipts()) - base[2])
        calls = (h.sources.call_count - base[3], h.lanes.call_count - base[4])
        tc.assertEqual(calls, (1, 2) if d[1] > 0 and d[2] > 0 else (0, 0))
        digits = "".join(str(x) for x in (*d, int(wake.stopped)))
        if label in ("F", "L", "M") and not neg:
            after = (runs[0], len(h.ledger()), len(h.receipts()))
            tc.assertEqual(wake.poll(), "stopped")
            tc.assertEqual(wake.receive(e), "stopped")
            tc.assertEqual((runs[0], len(h.ledger()), len(h.receipts())), after)
        return f"{label} {digits}"


def trace(neg=False, tc=None):
    return [measure(label, neg, tc) for label in LABELS]


def _bytes(lines):
    return "".join(x + "\n" for x in lines).encode()


class WakeTest(unittest.TestCase):
    def test_fixtures(self):
        self.assertEqual(trace(tc=self), EXPECTED)

    def test_negative_control(self):
        good, bad = _bytes(trace(tc=self)), _bytes(trace(True, tc=self))
        self.assertNotEqual(good, bad)
        diff = [x for x, y in zip(good.splitlines(), bad.splitlines()) if x != y]
        self.assertEqual([x[:2] for x in diff], [b"M "])

    def test_uncertain_runner(self):
        for boom in (mock.Mock(side_effect=RuntimeError("?")),
                     mock.Mock(return_value={"status": "BLOCKED_OR_UNKNOWN", "failed_or_unknown": 1})):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b.OfflineIntake, "run", boom):
                h, binding, store, wake = _setup(tmp, True)
                self.assertEqual(wake.receive(_event(binding, "opened")), "stopped")
                n = boom.call_count
                self.assertEqual(wake.poll(), "stopped")
                self.assertEqual(wake.receive(_event(binding, "opened")), "stopped")
                self.assertEqual(boom.call_count, n)
                self.assertTrue(wake.stopped)
                self.assertFalse(hasattr(wake, "reset"))

    def test_default_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            h, binding, store, _ = _setup(tmp, True)
            wake = rw.LocalWake(store, h.controller().config, dict(c.ENV), api=h.api, sources=h.sources,
                                lanes=h.lanes, preflight=h.preflight, now=lambda: c.NOW)
            self.assertFalse(wake.enabled)


def main(argv):
    if len(argv) > 1 and argv[1] in ("emit", "neg"):
        sys.stdout.buffer.write(_bytes(trace(argv[1] == "neg")))
        sys.stdout.flush()
        return 0
    unittest.main(argv=argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
