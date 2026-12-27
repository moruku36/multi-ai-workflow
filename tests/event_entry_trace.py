"""Offline measured trace for tools/event_entry.py; prints one line per scenario."""
import contextlib
import sqlite3
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import check_review_wake as w
import closed_record as a
import event_entry
import manual_wake as m
import review_webhook_ingress as i

LETTERS = dict(complete="K", rejected="J", ignored="I", duplicate="U",
               stopped="T", disabled="D", busy="B")
QUIET = ("stopped", "disabled", "busy", "rejected")
ACTIONS = dict(R="reopened", S="synchronize", V="ready_for_review", C="closed")
# H = same delivery, N = new delivery id with the same body, P = poll.
STEPS = dict(O="HP", R="H", S="H", V="H", D="HP", X="H", C="H", F="H", M="H",
             A="H", E="HP", Z="HP", U="HHNP", P="PH", HP="HP", PH="PH", L="HPH")
WAIT = 10


def need(condition, message):
    if not condition:
        raise AssertionError(message)


def same(actual, sent):
    return actual.keys() == sent.keys() and all(actual[x] is sent[x] for x in sent)


class Run:
    def __init__(self, tmp, label):
        self.h, self.b, _store, k = w._setup(tmp, True, dict(D="D", X="S").get(label, ""))
        self.path = Path(tmp) / "x.db"
        a.provision(self.path, self.b)
        op = m.Operator()
        self.owner = m.ManualWake(
            self.path, self.b, k.config, k.environ, operator=op,
            verifier=lambda q: m.Evidence(q, *([True] * 10)), enabled=True, **k.deps)
        if label != "Z":
            need(self.owner.recover(op, self.owner.request()) is True, "recovery")
        options = {} if label == "E" else dict(enabled=True)
        self.entry = event_entry.EventEntry(self.owner, w.w.FAKE_SECRET, **options)
        self.receives = self.polls = self.ingests = 0
        self.errors, self.codes = [], []
        self.inject = label == "L"
        self.hold = False
        self.entered, self.release = threading.Event(), threading.Event()
        binding = i.RepositoryBinding(43, 1, w.c.TARGET) if label == "M" else self.b
        event = w._event(binding, ACTIONS.get(label, "opened"))
        raw = event["raw_body"] + b" \n"
        signature = w.w._sign(raw, w.w.FAKE_SECRET)
        if label == "F":
            signature = signature[:-1] + ("1" if signature[-1] == "0" else "0")
        self.sent = dict(event, raw_body=raw, signature=signature, secret=w.w.FAKE_SECRET)
        self.extra = (("X-HUB-signature-256", signature),) if label == "A" else ()

    def headers(self):
        return (("x-GitHub-EVENT", self.sent["event"]),
                ("X-Unrelated-Secret", "not the secret"),
                ("X-GITHUB-delivery", self.sent["delivery_id"]),
                ("x-hub-SIGNATURE-256", self.sent["signature"])) + self.extra

    def pause(self):
        if self.hold:
            self.hold = False
            self.entered.set()
            need(self.release.wait(WAIT), "contender did not finish")

    def counts(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT count(*) FROM deliveries").fetchone()[0]
        central, receipts = len(self.h.ledger()), len(self.h.receipts())
        need(self.h.sources.call_count == central, "sources count")
        need(self.h.lanes.call_count == 2 * central, "lanes count")
        result = (self.receives, self.polls, self.ingests, rows, central, receipts)
        need(all(0 <= n <= 9 for n in result), "counter width")
        return result

    def call(self, kind):
        before = self.h.api.call_count
        if kind == "N":
            self.sent = dict(self.sent, delivery_id=str(uuid.uuid4()))
        if kind == "P":
            status = self.entry.poll()
        else:
            status = self.entry.webhook("POST", self.headers(), self.sent["raw_body"])
        need(not self.errors, self.errors)
        if status in QUIET:
            need(self.h.api.call_count == before, "API used by " + status)
        self.codes.append(LETTERS[status] + "".join(map(str, self.counts())))

    def overlap(self, held, contender):
        """Hold the first delegation on this thread while a worker contends."""
        failures = []

        def contend():
            try:
                need(self.entered.wait(WAIT), "first call was not delegated")
                self.call(contender)
            except BaseException as exc:
                failures.append(exc)
            finally:
                self.release.set()

        self.hold = True
        thread = threading.Thread(target=contend, daemon=True)
        thread.start()
        try:
            self.call(held)
        finally:
            thread.join(3 * WAIT)
        need(not thread.is_alive(), "contender still running")
        if failures:
            raise failures[0]


@contextlib.contextmanager
def spies(run):
    real_receive, real_poll = m.ManualWake.receive, m.ManualWake.poll
    real_ingest = i.ReviewWebhookIngress.ingest_webhook

    def receive(self, event):
        run.receives += 1
        need(self is run.owner and type(event) is dict, "receive owner")
        need(same(event, run.sent), "receive arguments changed")
        run.pause()
        return real_receive(self, event)

    def poll(self):
        run.polls += 1
        need(self is run.owner, "poll owner")
        run.pause()
        return real_poll(self)

    def ingest(self, **kw):
        run.ingests += 1
        if not same(kw, run.sent):
            run.errors.append("ingest arguments changed")
        if run.inject:
            run.inject = False
            raise i.PersistenceError("unknown")
        return real_ingest(self, **kw)

    with mock.patch.object(m.ManualWake, "receive", receive), \
            mock.patch.object(m.ManualWake, "poll", poll), \
            mock.patch.object(i.ReviewWebhookIngress, "ingest_webhook", ingest):
        yield


def broken_poll():
    """Negative control: the candidate reports a busy poll as complete."""
    real = event_entry.EventEntry.poll

    def poll(self):
        status = real(self)
        return "complete" if status == "busy" else status

    return mock.patch.object(event_entry.EventEntry, "poll", poll)


def trace(label, neg):
    change = broken_poll() if neg and label == "HP" else contextlib.nullcontext()
    with tempfile.TemporaryDirectory() as tmp:
        run = Run(tmp, label)
        with spies(run), change:
            steps = STEPS[label]
            if label in ("HP", "PH"):
                run.overlap(steps[0], steps[1])
                steps = steps[1:]
            for kind in steps:
                run.call(kind)
        need(not run.errors, run.errors)
        return " ".join([label] + run.codes)


def raises(kind, function, *args):
    try:
        function(*args)
    except kind:
        return True
    return False


def direct_checks():
    class Text(str):
        pass

    with tempfile.TemporaryDirectory() as tmp:
        run = Run(tmp, "direct")
        make, owner, entry = event_entry.EventEntry, run.owner, run.entry
        base, body, seen = run.headers(), run.sent["raw_body"], []
        need({n for n in dir(make) if not n.startswith("_")} == {"webhook", "poll"}, "surface")
        for bad in (None, object(), m.ManualWake):
            need(raises(TypeError, make, bad, b"s" * 16), "owner accepted")
        for bad in (None, b"", b"s" * 15, bytearray(b"s" * 16), "s" * 16):
            need(raises(ValueError, make, owner, bad), "secret accepted")

        def receive(self, event):
            seen.append(event)
            return "recorded"

        def poll(self):
            seen.append("poll")
            return "recorded"

        def fail(self, *args):
            raise RuntimeError("owner")

        def reenter(self, *args):
            return entry.poll(), entry.webhook("BAD", (), b"")

        filler = ("X-A", "v")
        good = [(base, b"x"), (base, b"x" * 1048576), (base + (filler,) * 60, body)]
        good += [(base + (pair,), body) for pair in
                 (("n" * 128, "v"), ("!#$%&'*+-.^_`|~9", " ~"), ("X-A", "v" * 1024))]
        bad = [(x, base, body) for x in ("post", "GET", "", b"POST", None, Text("POST"))]
        bad += [("POST", base, x) for x in
                (b"", b"x" * 1048577, bytearray(b"x"), memoryview(b"x"), "x", None)]
        pairs = [["X-A", "v"], ("X-A",), ("X-A", "v", "w"), "ab", None]
        pairs += [(x, "v") for x in
                  ("", "n" * 129, "a b", "a:", "a\n", "\u00e9", b"X-A", Text("X-A"))]
        pairs += [("X-A", x) for x in
                  ("", "v" * 1025, "a\n", "a\tb", "\x00", "\x7f", "\u00e9", b"v", Text("v"))]
        critical = (0, 2, 3)
        pairs += [(base[n][0].swapcase(), base[n][1]) for n in critical]
        tables = [(), None, list(base), base + (filler,) * 61]
        tables += [base + (pair,) for pair in pairs]
        tables += [base[:n] + base[n + 1:] for n in critical]
        tables += [((base[0][0], x),) + base[1:] for x in ("push", "Pull_Request")]
        bad += [("POST", table, body) for table in tables]

        with mock.patch.object(m.ManualWake, "receive", receive), \
                mock.patch.object(m.ManualWake, "poll", poll):
            for args in bad:
                need(entry.webhook(*args) == "rejected" and not seen, "malformed accepted")
            for headers, raw in good:
                need(entry.webhook("POST", headers, raw) == "recorded", "valid refused")
                need(len(seen) == 1, "delegation count")
                need(same(seen.pop(), dict(run.sent, raw_body=raw)), "delegated values")
            need(entry.poll() == "recorded" and seen == ["poll"], "poll route")
            seen.clear()
            for off in (make(owner, b"s" * 16), make(owner, b"s" * 16, enabled=1)):
                need(off.webhook("POST", base, body) == "disabled", "disabled webhook")
                need(off.webhook("BAD", (), b"") == "disabled", "disabled malformed")
                need(off.poll() == "disabled" and not seen, "disabled poll")
        for spy in (fail, reenter):
            with mock.patch.object(m.ManualWake, "receive", spy), \
                    mock.patch.object(m.ManualWake, "poll", spy):
                for function, args in ((entry.webhook, ("POST", base, body)), (entry.poll, ())):
                    if spy is fail:
                        need(raises(RuntimeError, function, *args), "error hidden")
                    else:
                        need(function(*args) == ("busy", "busy"), "reentry")


def main(args):
    if args not in ([], ["neg"]):
        raise SystemExit("usage: event_entry_trace.py [neg]")
    direct_checks()
    lines = [trace(label, args == ["neg"]) for label in STEPS]
    sys.stdout.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
