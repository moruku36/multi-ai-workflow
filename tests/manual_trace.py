"""Synthetic offline trace of ManualWake. Prints one 14-digit line."""
import contextlib
import copy
import dataclasses
import io
import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path

if not __debug__:
    raise SystemExit("manual_trace requires assertions (do not run with -O)")

import closed_record as a
import check_review_wake as w
import review_webhook_ingress as i
import manual_wake as m

LOG = []
CUR = [None]
F2 = {"poll": 0, "receive": 0, "ingest": 0}
FLAGS = tuple(f.name for f in dataclasses.fields(m.Evidence) if f.name != "request")
TABLES = ("deliveries", "latest_polls", "consumed_pairs")
FAULT_FLAG = {7: "old_writer_retired", 8: "history_continuous", 9: "no_pending",
              10: "central_reconciled", 11: "target_reconciled"}
VERIFIED = {2, 7, 8, 9, 10, 11, 12, 13}
FIXTURES = []
_ADVANCE = a.advance


def _count(cls, name, key):
    orig = getattr(cls, name)

    def spy(*args, **kw):
        F2[key] += 1
        return orig(*args, **kw)

    setattr(cls, name, spy)


def _advance_spy(p, b, record, *args, **kw):
    o = CUR[0]
    LOG.append(("advance", p, b, record, o._busy, o.stopped))
    return _ADVANCE(p, b, record, *args, **kw)


def install():
    _count(w.rw.LocalWake, "poll", "poll")
    _count(w.rw.LocalWake, "receive", "receive")
    _count(i.ReviewWebhookIngress, "ingest_webhook", "ingest")
    a.advance = _advance_spy


def _raiser(exc):
    def fail(req):
        raise exc("synthetic verifier failure")
    return fail


class Fx:
    def __init__(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        FIXTURES.append(self.td)
        tmp = self.td.name
        h, b, s, k = w._setup(tmp, True)
        self.h, self.k = h, k
        self.b = i.RepositoryBinding(42, 1, w.c.TARGET)
        self.p = Path(tmp) / "x.db"
        a.provision(self.p, self.b)
        self.event = w._event(self.b, "opened")
        self.ident = a.inspect_record(self.p, self.b).identity
        self.behave = self.ev

    def ev(self, req, **flags):
        kw = dict.fromkeys(FLAGS, True)
        kw.update(flags)
        return m.Evidence(request=req, **kw)

    def owner(self):
        op = m.Operator()

        def verifier(req):
            o = CUR[0]
            LOG.append(("verify", req, o._busy, o.stopped))
            return self.behave(req)

        o = m.ManualWake(self.p, self.b, self.k.config, self.k.environ, **self.k.deps,
                         enabled=True, operator=op, verifier=verifier)
        return o, op

    def gen(self):
        rec = a.inspect_record(self.p, self.b)
        assert type(rec) is a.Record and rec.identity == self.ident
        return rec.generation

    def rows(self):
        con = sqlite3.connect(str(self.p))
        try:
            out = []
            for t in TABLES:
                try:
                    out.append(sorted(con.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr))
                except sqlite3.OperationalError as e:
                    out.append(("unavailable", str(e)))
            return out
        finally:
            con.close()

    def snap(self):
        h = self.h
        return (h.api.call_count, copy.deepcopy(h.ledger()), copy.deepcopy(h.receipts()),
                h.sources.call_count, h.lanes.call_count, self.rows(), dict(F2))


def fresh(o, fx):
    r = o.request()
    assert type(r) is m.Request, r
    assert r.binding == fx.b and r.identity == fx.ident and r.generation == fx.gen()
    return r


def _calls(o, call):
    CUR[0] = o
    LOG.clear()
    r = call()
    return r, list(LOG)


def _check_log(fx, log, req, kinds, g):
    assert tuple(e[0] for e in log) == tuple(kinds), log
    for e in log:
        if e[0] == "verify":
            assert e[1] is req and e[2] is True and e[3] is True, e
        else:
            _, p, b, rec, busy, closed = e
            assert Path(p).resolve() == fx.p.resolve() and b == fx.b
            assert type(rec) is a.Record and rec.identity == fx.ident and rec.generation == g
            assert busy is True and closed is True


def denied(fx, o, op, req, kinds=(), opened=False):
    g, s0 = fx.gen(), fx.snap()
    r, log = _calls(o, lambda: o.recover(op, req))
    assert r is False, r
    _check_log(fx, log, req, kinds, g)
    assert fx.gen() == g and fx.snap() == s0
    if opened:
        assert not o.stopped
    else:
        assert o.stopped
        assert o.poll() == "stopped" and o.receive(fx.event) == "stopped" and o.stopped
        assert fx.snap() == s0 and fx.gen() == g


def granted(fx, o, op, req):
    g, s0 = fx.gen(), fx.snap()
    r, log = _calls(o, lambda: o.recover(op, req))
    assert r is True, r
    _check_log(fx, log, req, ("verify", "advance"), g)
    assert not o.stopped and fx.gen() == g + 1 and fx.snap() == s0


def g2_attempt(fx, o, op, n, pending):
    g = fx.gen()
    req = fresh(o, fx)
    use_op, use_req, beh = op, req, fx.ev
    if n == 1:
        use_op = None
    elif n == 2:
        beh = lambda q: None
    elif n == 3:
        use_op = m.Operator()
    elif n == 4:
        use_req = dataclasses.replace(req, binding=i.RepositoryBinding(43, 1, w.c.TARGET))
    elif n == 5:
        use_req = dataclasses.replace(req, generation=g + 1)
    elif n == 6:
        use_req = dataclasses.replace(req, generation=True)
    elif n in FAULT_FLAG:
        if not (pending and n == 9):
            beh = lambda q: fx.ev(q, **{FAULT_FLAG[n]: False})
    elif n == 12:
        beh = _raiser(RuntimeError)
    elif n == 13:
        beh = lambda q: fx.ev(q, room=1)
    fx.behave = beh
    s0 = fx.snap()
    r, log = _calls(o, lambda: o.recover(use_op, use_req))
    fx.behave = fx.ev
    if r is True:
        _check_log(fx, log, use_req, ("verify", "advance"), g)
        assert not o.stopped and fx.gen() == g + 1 and fx.snap() == s0
        return "1"
    assert r is False, r
    _check_log(fx, log, use_req, ("verify",) if n in VERIFIED else (), g)
    assert o.stopped and fx.gen() == g and fx.snap() == s0
    assert o.poll() == "stopped" and o.receive(fx.event) == "stopped" and o.stopped
    assert fx.snap() == s0 and fx.gen() == g
    denied(fx, o, op, req)  # faults removed, same spent request
    return "2"


def g2(pending):
    fx = Fx()
    o, op = fx.owner()
    out = []
    for n in range(1, 15):
        if pending and n == 10:
            fx = Fx()
            o, op = fx.owner()
        out.append(g2_attempt(fx, o, op, n, pending))
    return "".join(out)


def extras():
    fx = Fx()
    o, op = fx.owner()
    r = fresh(o, fx)
    wrong = str(uuid.uuid4())
    while wrong == fx.ident:
        wrong = str(uuid.uuid4())
    denied(fx, o, op, dataclasses.replace(r, identity=wrong))
    denied(fx, o, op, r)
    r = fresh(o, fx)
    denied(fx, o, op, dataclasses.replace(r, challenge=object()))
    denied(fx, o, op, r)
    r = fresh(o, fx)
    denied(fx, o, op, dataclasses.replace(r, generation=False))
    denied(fx, o, op, r)
    r1, r2 = fresh(o, fx), fresh(o, fx)
    denied(fx, o, op, r1)
    denied(fx, o, op, r2)
    cached = fx.ev(fresh(o, fx))
    r = fresh(o, fx)
    fx.behave = lambda q: cached
    denied(fx, o, op, r, ("verify",))
    for flag in FLAGS:
        r = fresh(o, fx)
        fx.behave = lambda q, f=flag: fx.ev(q, **{f: False})
        denied(fx, o, op, r, ("verify",))
    r = fresh(o, fx)
    fx.behave = _raiser(KeyboardInterrupt)
    denied(fx, o, op, r, ("verify",))
    fx.behave = fx.ev
    denied(fx, o, op, r)
    unused = fresh(o, fx)
    o2, op2 = fx.owner()
    denied(fx, o2, op2, unused)
    denied(fx, o2, op, fresh(o2, fx))
    nested = []

    def beh(q):
        nested.append((o.request(), o.recover(op, q), o.poll(), o.receive(fx.event),
                       o._busy, o.stopped))
        return fx.ev(q)

    r = fresh(o, fx)
    fx.behave = beh
    granted(fx, o, op, r)
    fx.behave = fx.ev
    assert nested == [(None, False, "stopped", "stopped", True, True)], nested
    assert o.request() is None
    denied(fx, o, op, r, opened=True)
    denied(fx, o, op, m.Request(fx.b, fx.ident, fx.gen(), object()), opened=True)
    o3, op3 = fx.owner()
    s0 = fx.snap()
    assert o3.stopped and o3.poll() == "stopped" and o3.receive(fx.event) == "stopped"
    assert fx.snap() == s0 and fx.gen() == 1
    r3 = fresh(o3, fx)
    denied(fx, o3, op3, dataclasses.replace(r3, generation=True))
    denied(fx, o3, op3, r3)
    seen = []
    real = a.guard

    def bad_guard(*args, **kw):
        seen.append((o.request(), o.recover(op, r), o._busy, o.stopped))
        raise OSError("synthetic guard failure")

    s0 = fx.snap()
    CUR[0] = o
    a.guard = bad_guard
    try:
        o.poll()
    finally:
        a.guard = real
    assert seen == [(None, False, True, True)], seen
    assert o.stopped and fx.snap() == s0 and fx.gen() == 1
    denied(fx, o, op, r)


def stale(first):
    fx = Fx()
    o1, op1 = fx.owner()
    granted(fx, o1, op1, fresh(o1, fx))
    o2, op2 = fx.owner()
    assert o2.stopped
    granted(fx, o2, op2, fresh(o2, fx))
    s0 = fx.snap()
    entries = [o1.poll, lambda: o1.receive(fx.event)]
    if first == "H":
        entries.reverse()
    assert [f() for f in entries] == ["stopped", "stopped"] and o1.stopped
    assert fx.snap() == s0 and fx.gen() == 2
    rq = o1.request()
    if rq is not None:
        denied(fx, o1, op1, rq)
    assert not o2.stopped and fx.gen() == 2
    h = fx.h

    def counts():
        return (len(h.ledger()), len(h.receipts()), h.sources.call_count, h.lanes.call_count)

    c0 = counts()
    CUR[0] = o2
    assert o2.poll() == "complete"
    c1 = counts()
    assert tuple(y - x for x, y in zip(c0, c1)) == (1, 1, 1, 2), (c0, c1)
    o2.poll()
    assert counts() == c1
    assert fx.gen() == 2


def commit_fault(kind):
    real, hits = a._commit, []

    def fault(*args, **kw):
        hits.append(kind)
        if kind == "before":
            raise OSError("synthetic precommit fault")
        if kind == "after":
            real(*args, **kw)
            raise OSError("synthetic lost response")
        side = a._side_read

        def lost(*x, **y):
            raise OSError("synthetic reread fault")

        a._side_read = lost
        try:
            return real(*args, **kw)
        finally:
            a._side_read = side

    return real, fault, hits


def faults():
    for kind, want in (("before", 0), ("after", 1), ("reread", 1)):
        fx = Fx()
        o, op = fx.owner()
        req = fresh(o, fx)
        s0 = fx.snap()
        real, fault, hits = commit_fault(kind)
        CUR[0] = o
        LOG.clear()
        a._commit = fault
        try:
            r = o.recover(op, req)
        finally:
            a._commit = real
        log = list(LOG)
        assert hits and r is False and o.stopped, (kind, hits, r)
        _check_log(fx, log, req, ("verify", "advance"), 0)
        assert fx.snap() == s0
        assert o.poll() == "stopped" and o.receive(fx.event) == "stopped" and o.stopped
        assert fx.snap() == s0 and fx.gen() == want, kind
        assert o.request() is None
        denied(fx, o, op, req)
        assert o.request() is None and o.stopped
        o2, op2 = fx.owner()
        granted(fx, o2, op2, fresh(o2, fx))
        assert o.stopped and o.request() is None


def boot_inert():
    fx = Fx()
    real, hits = a.inspect_record, []

    def lost(*x, **y):
        hits.append(1)
        raise OSError("synthetic inspect fault")

    a.inspect_record = lost
    try:
        o, op = fx.owner()
    finally:
        a.inspect_record = real
    assert hits and o.stopped and o.request() is None
    denied(fx, o, op, m.Request(fx.b, fx.ident, fx.gen(), object()))
    assert o.request() is None and fx.gen() == 0


def guard_uncertain():
    for entry in ("P", "H"):
        fx = Fx()
        o, op = fx.owner()
        granted(fx, o, op, fresh(o, fx))
        g, s0 = fx.gen(), fx.snap()
        real, fault, hits = commit_fault("after")
        CUR[0] = o
        a._commit = fault
        try:
            if entry == "P":
                o.poll()
            else:
                o.receive(fx.event)
        finally:
            a._commit = real
        assert hits and o.stopped and fx.snap() == s0 and fx.gen() == g, entry
        assert o.poll() == "stopped" and o.receive(fx.event) == "stopped"
        assert fx.snap() == s0 and fx.gen() == g


def main(argv):
    if len(argv) > 1 or (argv and argv[0] != "pending"):
        raise SystemExit("usage: manual_trace.py [pending]")
    pending = bool(argv)
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            install()
            line = g2(pending)
            extras()
            stale("P")
            stale("H")
            faults()
            boot_inert()
            guard_uncertain()
    finally:
        for td in FIXTURES:
            td.cleanup()
    assert len(line) == 14 and set(line) <= {"1", "2"}, line
    sys.stdout.write(line + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
