#!/usr/bin/env python3
"""Joint G1/G3 ManualWake trace over synthetic SQLite fixtures (offline, stdlib only)."""
import contextlib
import os
import sqlite3
import sys
import tempfile
import traceback
from unittest import mock

import delegation_trace as t
import manual_wake as m

a = t.a
ARGS = sys.argv[1:]
NEG = ARGS == ['boot']


def log(*x):
    print('[joint_trace]', *x, file=sys.stderr, flush=True)


class Own:
    __slots__ = ('d', 'op', 'log')


def owner(f):
    o = Own()
    o.op, o.log = m.Operator(), []
    seen = o.log

    def verify(req):
        seen.append(req)
        return m.Evidence(req, *([True] * len(m.FLAGS)))

    o.d = m.ManualWake(f.p, f.b, f.k.config, f.k.environ, **f.k.deps, enabled=True,
                       fresh=f.fresh, operator=o.op, verifier=verify)
    assert type(o.d) is m.ManualWake and o.d.stopped is True, o.d.stopped
    t.clean(o.d)
    return o


def tr(fn):
    try:
        return ('ok', fn())
    except Exception as e:
        return ('err', type(e).__name__, str(e))


def sd(f):
    return tr(lambda: t.side(f.p))


def rec(f):
    try:
        return a.inspect_record(f.p, f.b)
    except Exception:
        return None


def fp(f):
    q = a.side_path(f.p)
    return (q.read_bytes() if q.exists() else None,
            tr(lambda: t.ro(f.p, 'SELECT type, name, sql FROM sqlite_master ORDER BY type, name')),
            tr(lambda: t.ro(f.p, f'SELECT * FROM {a.MARK}')))


def closed(f, o, order='PH'):
    got = [t.go(f, o.d, r, 'closed') for r in order]
    assert got == [2] * len(order), got


def M(f, o, inject=None):
    b0, s0, r0, n0 = t.snap(f), sd(f), rec(f), len(o.log)
    req = o.d.request()
    if inject is not None:
        assert type(req) is m.Request and r0 is not None, (req, r0)
        assert req.identity == r0.identity and req.generation == r0.generation, (req, r0)
    with (contextlib.nullcontext() if inject is None else inject):
        r = o.d.recover(o.op, req)
    assert r is True or r is False, r
    b1 = t.snap(f)
    assert b1 == b0, (b0, b1)
    t.clean(o.d)
    if r:
        L = o.d._lease
        assert type(req) is m.Request and len(o.log) == n0 + 1 and o.log[-1] is req, o.log
        assert type(L) is a.Record and r0 is not None, (L, r0)
        assert L.identity == r0.identity == req.identity, (L, r0, req)
        assert L.generation == r0.generation + 1 == req.generation + 1, (L, r0, req)
        s1 = sd(f)
        assert rec(f) == L and s1 != s0 and s1[0] == 'ok' and s1[1][0][0] == L.generation, (s0, s1)
        assert o.d.stopped is False, o.d.stopped
        f.L = L
        return 1
    assert o.d.stopped is True, o.d.stopped
    assert sd(f) == s0 and rec(f) == r0, (s0, sd(f), r0)
    assert len(o.log) == n0 + (inject is not None), (n0, o.log)
    assert inject is None or o.log[-1] is req
    return 2


def fgo(f, d, route, fault):
    t.T.fault = fault
    try:
        dg = t.go(f, d, route, 'live')
    finally:
        t.T.fault = None
    e = t.T.last
    assert e is not None and e.get('hits', 0) >= 1 and e['f2stopped'] is True, e
    return dg


def forked(route):
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        rfd, wfd = os.pipe()
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                os.close(rfd)
                o = owner(f)
                assert M(f, o) == 1
                ev = t.w._event(f.b, 'opened') if route == 'H' else None
                s0 = t.side(f.p)
                base = t.snap(f)
                t.T.d, t.T.f, t.T.ev, t.T.base = o.d, f, [], base

                def entry(self, *x):
                    c = 3
                    try:
                        g = [e for e in t.T.ev if e['k'] == 'g']
                        s1 = t.side(f.p)
                        assert len(x) == (route == 'H'), x
                        assert s0 and s1 and len(s0) == len(s1) == 1, (s0, s1)
                        assert s0[0][0] == s1[0][0] == 1 and s0[0][1] != s1[0][1], (s0, s1)
                        assert o.d.stopped is True
                        assert t.snap(f) == base
                        assert len(g) == 1 and g[0]['ok'] and g[0]['route'] == route, g
                        assert g[0]['lease'] is f.L and self.store is g[0]['store'], g
                        assert self.fresh is f.fresh
                        assert t.ok(lambda: t.clean(o.d))
                        tok = s1[0][1].encode()
                        assert os.write(wfd, tok) == len(tok)
                        c = 37
                    except BaseException:
                        traceback.print_exc()
                    finally:
                        sys.stderr.flush()
                        os._exit(c)

                with mock.patch.object(t.LW, 'poll' if route == 'P' else 'receive', entry):
                    if route == 'H':
                        o.d.receive(ev)
                    else:
                        o.d.poll()
            except BaseException:
                traceback.print_exc()
                code = 1
            finally:
                sys.stderr.flush()
                os._exit(code)
        os.close(wfd)
        buf = b''
        try:
            while True:
                chunk = os.read(rfd, 4096)
                if not chunk:
                    break
                buf += chunk
        finally:
            os.close(rfd)
            _, st = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(st)
        assert code == 37, (route, code)
        s = t.side(f.p)
        assert len(buf) == 32 and s == [(1, buf.decode())], (buf, s)
        r = rec(f)
        assert r is not None and r.generation == 1, r
        fp0 = fp(f)
        closed(f, owner(f))
        assert fp(f) == fp0 and rec(f) == r
    log('fork', route, 'child exited 37 inside delegate; reopen P,H closed')


def pristine():
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        s = sd(f)
        for _ in range(2):
            closed(f, owner(f))
        assert sd(f) == s and rec(f).generation == 0
    log('clean provision: owner and reopen P,H closed')


def healthy(order):
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        o = owner(f)
        assert M(f, o) == 1
        got = [t.go(f, o.d, r, 'live') for r in order]
        assert got == [1, 0], got
        r1, s1 = rec(f), sd(f)
        closed(f, owner(f), order[::-1])
        assert rec(f) == r1 and sd(f) == s1
    log('healthy', order, 'then clean reopen closed')


def g1():
    for r in 'PH':
        forked(r)
    pristine()
    healthy('PH')
    healthy('HP')
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        o = owner(f)
        assert M(f, o) == 1
        out.append(fgo(f, o.d, 'P', ('P', '_read_tx', RuntimeError('injected'))))
        out += [t.go(f, o.d, 'P', 'closed'), t.go(f, o.d, 'H', 'closed')]
        o2 = owner(f)
        k = 'closed'
        if NEG:
            assert M(f, o2) == 1
            k = 'live'
        out += [t.go(f, o2.d, 'P', k), t.go(f, o2.d, 'H', k)]
    log('G1 A', out)
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        o = owner(f)
        assert M(f, o) == 1
        out.append(fgo(f, o.d, 'H', ('H', 'ingest_webhook', t.w.i.PersistenceError('unknown'))))
        o2 = owner(f)
        out += [t.go(f, o2.d, 'P', 'closed'), t.go(f, o2.d, 'H', 'closed')]
    log('G1', out)
    return out


def corrupt(kind):
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmp2:
        f = t.Fx(tmp)
        o0 = owner(f)
        assert M(f, o0) == 1
        del o0
        q = a.side_path(f.p)
        if kind == 'missing':
            q.unlink()
        elif kind == 'trunc':
            n = q.stat().st_size
            assert n > 1, n
            os.truncate(q, n // 2)
        elif kind == 'marker':
            c = sqlite3.connect(f.p, isolation_level=None)
            try:
                c.execute(f'DROP TABLE {a.MARK}')
            finally:
                c.close()
        elif kind == 'ingress':
            assert f.p.is_file()
            for sfx in ('', '-wal', '-shm', '-journal'):
                (f.p.parent / (f.p.name + sfx)).unlink(missing_ok=True)
            t.w.i.ReviewWebhookIngress(f.p, f.b)
            assert f.p.is_file() and q.exists()
        else:
            f2 = t.Fx(tmp2)
            key = lambda b: (b.installation_id, b.repository_id, b.full_name)
            assert f2.p != f.p and key(f2.b) == key(f.b), (f.b, f2.b)
            r1, r2 = rec(f), rec(f2)
            assert r1 is not None and r2 is not None and r1.identity != r2.identity, (r1, r2)
            q.write_bytes(a.side_path(f2.p).read_bytes())
        assert rec(f) is None, kind
        fp0 = fp(f)
        o = owner(f)
        dg = M(f, o)
        for dd in (o, owner(f)):
            closed(f, dd)
        assert fp(f) == fp0 and rec(f) is None, kind
        if kind in ('missing', 'ingress'):
            assert not t.ok(lambda: a.provision(f.p, f.b)), kind
            assert fp(f) == fp0 and rec(f) is None, kind
            o3 = owner(f)
            assert M(f, o3) == 2
            closed(f, o3)
            assert fp(f) == fp0
    log('G3 corrupt', kind, dg)
    return dg


def inject(kind):
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        o0 = owner(f)
        assert M(f, o0) == 1
        del o0
        o = owner(f)
        hits = []
        if kind == 'ingress':
            mk = mock.MagicMock(side_effect=sqlite3.OperationalError('injected write_tx'))
            cm = mock.patch.object(a._Store, '_write_tx', mk)
            count = lambda: mk.call_count
        else:
            real_connect, real_side = sqlite3.connect, a._connect

            class FailConn(sqlite3.Connection):
                def execute(self, sql, *x):
                    if isinstance(sql, str) and sql.strip().upper() == 'COMMIT':
                        hits.append(sql)
                        raise sqlite3.OperationalError('injected sidecar commit')
                    return super().execute(sql, *x)

            def delegated(*x, **k):
                return real_connect(*x, factory=FailConn, **k)

            def conn(q):
                with mock.patch.object(a.sqlite3, 'connect', delegated):
                    return real_side(q)

            cm = mock.patch.object(a, '_connect', conn)
            count = lambda: len(hits)
        dg = M(f, o, cm)
        assert count() >= 1, (kind, count())
        r1 = rec(f)
        assert r1 is not None and r1.generation == 1, r1
        assert o.d.request() is None
        assert M(f, o) == 2
        fp0 = fp(f)
        for dd in (o, owner(f)):
            closed(f, dd)
        assert fp(f) == fp0 and rec(f) == r1
    log('G3 inject', kind, dg)
    return dg


def gf(route, how):
    with tempfile.TemporaryDirectory() as tmp:
        f = t.Fx(tmp)
        o = owner(f)
        assert M(f, o) == 1
        n0, q = len(o.log), None
        if how == 'side':
            q = a.side_path(f.p)
            q.unlink()
            dg = t.go(f, o.d, route, 'gfail')
        else:
            mk = mock.MagicMock(side_effect=sqlite3.OperationalError('injected'))
            with mock.patch.object(a, how, mk):
                dg = t.go(f, o.d, route, 'gfail')
            assert mk.call_count >= 1, how
        r1 = rec(f)
        assert (r1 is None) if how == 'side' else (r1 is not None and r1.generation == 1), r1
        for dd in (o, owner(f)):
            closed(f, dd)
        assert len(o.log) == n0 and rec(f) == r1
        assert q is None or not q.exists()
    log('G3 live', route, how, dg)
    return dg


def g3():
    out = [corrupt(k) for k in ('missing', 'trunc', 'marker', 'ingress', 'foreign')]
    out += [inject('ingress'), inject('side')]
    out += [gf('P', '_side_read'), gf('H', '_commit'), gf('P', 'side')]
    log('G3', out)
    return out


def main():
    if ARGS not in ([], ['boot']):
        sys.exit('usage: joint_trace.py [boot]')
    if not __debug__:
        sys.exit('joint_trace: assertions disabled (-O)')
    log('start', 'negative boot' if NEG else 'normal')
    with mock.patch.object(a, 'guard', t.sguard), mock.patch.object(t.LW, 'poll', t.spoll), \
            mock.patch.object(t.LW, 'receive', t.srecv):
        l1 = g1()
        l3 = g3()
    e1 = [2, 2, 2, 1, 0, 2, 2, 2] if NEG else [2] * 8
    assert l1 == e1, (l1, e1)
    assert l3 == [2] * 10, l3
    log('done')
    sys.stdout.write(''.join(map(str, l1)) + '\n' + ''.join(map(str, l3)) + '\n')


if __name__ == '__main__':
    main()