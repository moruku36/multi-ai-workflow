import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import mock

import check_review_wake as w, closed_record as a
from durable_wake import DurableWake

NEG = sys.argv[1:] == ['boot']
ZERO, FULL = (0, 0, 0, 0), (1, 1, 1, 2)
SIDE = 'SELECT generation,token FROM closed'
LW = w.rw.LocalWake
OG, OP, OR = a.guard, LW.poll, LW.receive


class T:
    ev, f2s, stores = [], [], []
    d = f = base = fault = last = None


def ro(q, sql):
    q = Path(q)
    if not q.exists():
        return None
    c = sqlite3.connect(q.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def side(p):
    return ro(a.side_path(p), SIDE)


def snap(f):
    h = f.h
    return ((len(h.ledger()), len(h.receipts()), h.sources.call_count, h.lanes.call_count),
            h.api.call_count, ro(f.p, 'SELECT COUNT(*) FROM deliveries'))


def ok(fn):
    try:
        fn()
        return True
    except Exception:
        return False


def clean(d):
    sl = type(d).__slots__
    assert 'fresh' not in sl and not hasattr(d, 'fresh'), sl
    vals = [getattr(d, n, None) for n in sl] + list(getattr(d, '__dict__', {}).values())
    assert not any(isinstance(v, LW) for v in vals), vals


def classify(r, st, eff):
    if r == 'stopped' and st is True and eff == ZERO:
        return 2
    if r == 'complete' and st is False and eff == FULL:
        return 1
    if r in ('complete', 'deferred') and st is False and eff == ZERO:
        return 0
    raise AssertionError(('unclassified', r, st, eff))


def sguard(p, b, lease, route, *x, **kw):
    e = {'k': 'g', 'route': route, 'lease': lease, 'ok': False}
    T.ev.append(e)
    st = OG(p, b, lease, route, *x, **kw)
    e.update(ok=True, store=st)
    return st


def run(self, route, call):
    g = [e for e in T.ev if e['k'] == 'g']
    e = {'k': 'f', 'route': route, 'self': self, 'side': side(T.f.p), 'chk': {
        'guard': len(g) == 1 and g[0]['ok'] and g[0]['route'] == route,
        'store': bool(g) and self.store is g[0].get('store'),
        'fresh': self.fresh is T.f.fresh,
        'stopped': T.d.stopped is True,
        'clean': ok(lambda: clean(T.d)),
        'quiet': snap(T.f) == T.base}}
    T.ev.append(e)
    fl = T.fault if T.fault and T.fault[0] == route else None
    try:
        if fl is None:
            r = call()
        elif fl[1] == 'kbi':
            raise KeyboardInterrupt('injected')
        elif fl[1] == 'odd':
            r = 'odd-status'
        else:
            with mock.patch.object(self.store, fl[1], side_effect=fl[2]) as m:
                try:
                    r = call()
                finally:
                    e['hits'] = m.call_count
        e['ret'] = r
        return r
    except BaseException as x:
        e['exc'] = x
        raise
    finally:
        e['f2stopped'] = getattr(self, 'stopped', None)


def spoll(self):
    return run(self, 'P', lambda: OP(self))


def srecv(self, event):
    return run(self, 'H', lambda: OR(self, event))


class Fx:
    def __init__(self, tmp, fresh=None):
        self.h, self.b, self.s, self.k = w._setup(tmp, True)
        self.p = Path(self.s._db_path)
        assert self.p.is_absolute()
        a.provision(self.p, self.b)
        assert a.inspect_record(self.p, self.b).generation == 0
        self.fresh, self.L = fresh, None

    def boot(self):
        d = DurableWake(self.p, self.b, self.k.config, self.k.environ, **self.k.deps,
                        enabled=True, fresh=self.fresh)
        assert d.stopped is True
        clean(d)
        return d

    def grant(self, d):
        L = a.advance(self.p, self.b, a.inspect_record(self.p, self.b))
        assert L.generation == 1
        d._lease = self.L = L


def go(f, d, route, kind, ev=None):
    if route == 'H' and ev is None:
        ev = w._event(f.b, 'opened')
    T.d, T.f, T.ev = d, f, []
    T.base = b0 = snap(f)
    r = d.receive(ev) if route == 'H' else d.poll()
    b1 = snap(f)
    eff = tuple(y - x for x, y in zip(b0[0], b1[0]))
    gs = [e for e in T.ev if e['k'] == 'g']
    fs = [e for e in T.ev if e['k'] == 'f']
    assert type(r) is str and type(d.stopped) is bool, (r, d.stopped)
    clean(d)
    if kind == 'closed':
        assert not gs and not fs, T.ev
    else:
        assert len(gs) == 1 and gs[0]['route'] == route and gs[0]['lease'] is f.L, gs
    if kind == 'gfail':
        assert not gs[0]['ok'] and not fs, T.ev
    if kind == 'live':
        assert gs[0]['ok'] and len(fs) == 1 and fs[0]['route'] == route, T.ev
        assert all(fs[0]['chk'].values()), fs[0]['chk']
        T.f2s.append(fs[0]['self'])
        T.stores.append(gs[0]['store'])
        for xs in (T.f2s, T.stores):
            assert len({id(x) for x in xs}) == len(xs)
    else:
        assert r == 'stopped' and d.stopped is True and eff == ZERO and b1[1:] == b0[1:], (r, eff, b0, b1)
    T.last = fs[0] if fs else None
    return classify(r, d.stopped, eff)


def leased(seq, pre=None):
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        f = Fx(tmp)
        d = f.boot()
        f.grant(d)
        if pre:
            pre(f)
        for it in seq:
            if it == 'R':
                d = f.boot()
            elif it == 'N':
                d._lease = f.L = a.inspect_record(f.p, f.b)
            else:
                T.fault = it[2] if len(it) > 2 else None
                try:
                    out.append((go(f, d, it[0], it[1]), T.last))
                finally:
                    T.fault = None
    return out


def stale(f):
    assert a.advance(f.p, f.b, a.inspect_record(f.p, f.b)).generation == 2


def gfault(route, how):
    with tempfile.TemporaryDirectory() as tmp:
        f = Fx(tmp)
        d = f.boot()
        f.grant(d)
        q = None
        if how in ('side', 'ingress'):
            q = f.p if how == 'ingress' else Path(a.side_path(f.p))
            q.unlink()
            dg = go(f, d, route, 'gfail')
        else:
            with mock.patch.object(a, how, side_effect=sqlite3.OperationalError('injected')) as m:
                dg = go(f, d, route, 'gfail')
            assert m.call_count >= 1
        for dd in (d, f.boot()):
            for r in 'PH':
                assert go(f, dd, r, 'closed') == 2
        assert q is None or not q.exists()
        return dg


def refresh():
    C, calls = 'c' * 40, []

    def fresh(binding, pr, base, head, n, did):
        calls.append((binding, pr, base, head, n, did))
        return (binding, pr, n, base, C, 'eligible', False, False)

    with tempfile.TemporaryDirectory() as tmp:
        f = Fx(tmp, fresh)
        f.s.record_poll(binding=f.b, pr_number=1, snapshot_generation=1, disposition='eligible',
                        base_sha=w.c.BASE, head_sha=w.c.HEAD, central_seen=False, target_seen=True)
        f.h.memory.pulls[w.c.TARGET] = [w.c.pull(1, C)]
        d = f.boot()
        f.grant(d)
        with mock.patch.object(w.c, 'HEAD', C):
            ev = w._event(f.b, 'opened')
        assert go(f, d, 'H', 'live', ev) == 1
        assert calls == [(f.b, 1, w.c.BASE, C, 2, ev['delivery_id'])], calls
        assert f.h.receipts()[-1]['external_id'] == w.c.BASE + ':' + C
        lp = f.s.get_latest_poll(1)
        assert lp.head_sha == C and lp.snapshot_generation == 2 != f.L.generation
        assert go(f, d, 'P', 'live') == 0


def forked(route):
    with tempfile.TemporaryDirectory() as tmp:
        f = Fx(tmp)
        d = f.boot()
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                f.grant(d)
                s0 = side(f.p)
                go(f, d, route, 'live')
                s1 = T.last['side']
                g0, g1 = [x[0] for x in s0], [x[0] for x in s1]
                assert s0 and g0 == g1 and set(g0) == {1}
                assert [x[1] for x in s0] != [x[1] for x in s1]
                code = 37
            except BaseException:
                code = 1
            finally:
                os._exit(code)
        _, st = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(st) == 37, st
        assert a.inspect_record(f.p, f.b).generation == 1
        d2 = f.boot()
        for r in 'PH':
            assert go(f, d2, r, 'closed') == 2


def main():
    with mock.patch.object(a, 'guard', sguard), mock.patch.object(LW, 'poll', spoll), \
            mock.patch.object(LW, 'receive', srecv):
        forked('P')
        forked('H')
        with tempfile.TemporaryDirectory() as tmp:
            f = Fx(tmp)
            d = f.boot()
            assert [go(f, d, r, 'closed') for r in 'PH'] == [2, 2]
        assert gfault('P', 'ingress') == 2
        refresh()

        c = 'live' if NEG else 'closed'
        A = leased([('P', 'live', ('P', '_read_tx', RuntimeError('injected'))), ('P', 'closed'),
                    ('H', 'closed'), 'R'] + (['N'] if NEG else []) + [('P', c), ('H', c)])
        B = leased([('H', 'live', ('H', 'ingest_webhook', w.i.PersistenceError('unknown'))),
                    'R', ('P', 'closed'), ('H', 'closed')])
        for e in (A[0][1], B[0][1]):
            assert e['hits'] >= 1 and e['f2stopped'] is True, e
        l1 = [x for x, _ in A + B]
        assert l1 == ([2, 2, 2, 1, 0, 2, 2, 2] if NEG else [2] * 8), l1

        l2 = [gfault('P', '_side_read'), gfault('H', '_commit'), gfault('P', 'side')]
        assert l2 == [2, 2, 2], l2

        L3 = (leased([('P', 'live'), ('H', 'live'), 'R', ('H', 'closed'), ('P', 'closed')])
              + leased([('H', 'live'), ('P', 'live'), 'R', ('P', 'closed'), ('H', 'closed')])
              + leased([('P', 'gfail'), ('H', 'closed')], pre=stale)
              + leased([('P', 'live', ('P', 'kbi')), ('H', 'closed')])
              + leased([('H', 'live', ('H', 'odd')), ('P', 'closed')]))
        assert isinstance(L3[10][1].get('exc'), KeyboardInterrupt), L3[10][1]
        assert L3[12][1].get('ret') == 'odd-status', L3[12][1]
        l3 = [x for x, _ in L3]
        assert l3 == [1, 0, 2, 2, 1, 0, 2, 2, 2, 2, 2, 2, 2, 2], l3
    sys.stdout.write(''.join(map(str, l1)) + '\n' + ''.join(map(str, l2)) + '\n'
                     + ''.join(map(str, l3)) + '\n')


if __name__ == '__main__':
    main()
