#!/usr/bin/env python3
"""Offline synthetic history trace over the real manual-wake facade (temporary SQLite only)."""
import argparse
import contextlib
import copy
import inspect
import sqlite3
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

OUT = sys.stdout
GET, POST, PATCH = 'GET', 'POST', 'PATCH'
ZERO, FULL = (0, 0, 0, 0), (1, 1, 1, 2)
TABLES = ('deliveries', 'latest_polls', 'consumed_pairs')
CP = ('base_sha', 'head_sha', 'central_key', 'target_key', 'seen_central', 'seen_target')


class Fail(AssertionError):
    pass


def ck(cond, msg):
    if not cond:
        raise Fail(msg)


def g(o, k):
    return o[k] if isinstance(o, Mapping) else getattr(o, k)


def outcome(st, sp):
    ck(type(st) is str and type(sp) is bool, 'outcome types')
    return st, sp


LP = ('pr_number', 'snapshot_generation', 'base_sha', 'head_sha', 'disposition', 'central_seen', 'target_seen',
      'conflicted')
FIELDS = {'get_observation': ('status', 'pr_number', 'base_sha', 'head_sha', 'poll_generation', 'delivery_ids',
                              'suppressed', 'seen_central', 'seen_target'),
          'get_latest_poll': LP,
          'record_poll': ('outcome', 'conflicted', 'pr_number', 'snapshot_generation', 'base_sha', 'head_sha',
                          'disposition')}


def named(fn, *a, **kw):
    d = dict(inspect.signature(fn).bind(*a, **kw).arguments)
    extra = d.pop('kwargs', None)
    if isinstance(extra, dict):
        d.update(extra)
    return d


def first(seq, pred, msg, start=0):
    for i in range(start, len(seq)):
        if pred(seq[i]):
            return i
    raise Fail(msg)


class Case:
    def __init__(self, w, a, m, ci, neg):
        self.w, self.a, self.m, self.ci, self.neg = w, a, m, ci, neg
        self.A, self.B, self.C = w.c.BASE, w.c.HEAD, 'c' * 40
        self.ev, self.vlog, self.flog, self.stores, self.events = [], [], [], [], []
        self.fault, self.hits, self.seeded, self.api0, self.fstate, self.latest = False, 0, None, 0, None, None
        self.vcb, self.fcb = self.verify, self.fresh

    def verify(self, q):
        self.vlog.append(q)
        return self.m.Evidence(q, *([True] * 10))

    def fresh(self, binding, pr, base, head, n, did):
        pulls = copy.deepcopy(self.h.memory.pulls.get(self.w.c.TARGET))
        self.flog.append((binding, pr, base, head, n, did, pulls, getattr(binding, 'full_name', None)))
        self.ev.append(('fresh',))
        num, _, _, sb, sh = self.pull_state(pulls)
        return (binding, num, n, sb, sh, 'eligible', False, False)

    @staticmethod
    def pull_state(pulls):
        if not (isinstance(pulls, list) and len(pulls) == 1 and isinstance(pulls[0], dict)):
            return (None,) * 5
        p = pulls[0]

        def sha(k):
            return p[k].get('sha') if isinstance(p.get(k), dict) else None
        return p.get('number'), p.get('state'), p.get('draft'), sha('base'), sha('head')

    def hist(self, s, d=ZERO):
        db, lat = s['db'], self.latest
        return dict(led=len(s['led']), rec=len(s['rec']), deliveries=len(db['deliveries']),
                    latest=len(db['latest_polls']), latest_gen=lat['snapshot_generation'] if lat else '-',
                    consumed=len(db['consumed_pairs']),
                    flags='-' if self.seeded is None else '%d%d' % self.seeded,
                    effects='/'.join(map(str, d)))

    def apistate(self):
        cs = [c.args for c in self.h.api.call_args_list[self.api0:]]
        disc = f'/repos/{self.w.c.TARGET}/pulls'
        return (sum(len(x) >= 2 and x[0] == GET and type(x[1]) is str and x[1].split('?')[0] == disc for x in cs),
                sum(not x or x[0] != GET for x in cs))

    def log(self, **kv):
        print(' '.join(f'{k}={v}' for k, v in {'case': self.ci, **kv}.items()), file=sys.stderr)

    def inspect(self):
        r = self.a.inspect_record(self.p, self.b)
        ck(r.identity == self.ident and type(r.generation) is int, 'record identity')
        return r

    def db(self):
        con = sqlite3.connect(self.p.as_uri() + '?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        try:
            return {t: [dict(r) for r in con.execute(f'SELECT rowid AS _rowid, * FROM {t} ORDER BY rowid')]
                    for t in TABLES}
        finally:
            con.close()

    def snap(self):
        h = self.h
        led, rec = copy.deepcopy(h.ledger()), copy.deepcopy(h.receipts())
        for x in (led, rec):
            ck(isinstance(x, list) and all(isinstance(y, dict) for y in x), 'history shape')
        db = self.db()
        rows = [tuple(r[k] for k in CP) for r in db['consumed_pairs']]
        exp = [] if self.seeded is None else [(self.A, self.B, *self.keys, *self.seeded)]
        ck(rows == exp, 'consumed_pairs')
        lp = [{k: r[k] for k in LP} for r in db['latest_polls']]
        ck(lp == ([] if self.latest is None else [self.latest])
           and all(type(r[k]) is int for r in lp for k in LP[5:]), 'latest_polls')
        return dict(led=led, rec=rec, src=h.sources.call_count, ln=h.lanes.call_count,
                    api=len(h.api.call_args_list), db=db)

    def diff(self, s0, s1):
        api = []
        for c in self.h.api.call_args_list[s0['api']:]:
            ck(not c.kwargs and len(c.args) in (2, 3) and c.args[0] in (GET, POST, PATCH)
               and type(c.args[1]) is str, 'api call shape')
            api.append((c.args[0], c.args[1]))
        for k in ('led', 'rec'):
            ck(s1[k][:len(s0[k])] == s0[k], 'history rewritten')
        for t in ('deliveries', 'consumed_pairs'):
            ck(s1['db'][t][:len(s0['db'][t])] == s0['db'][t], 'rows rewritten')
        d = (len(s1['led']) - len(s0['led']), len(s1['rec']) - len(s0['rec']),
             s1['src'] - s0['src'], s1['ln'] - s0['ln'])
        return d, api

    def posts(self):
        return sum(c.args[:1] == (POST,) for c in self.h.api.call_args_list[self.api0:])

    def spies(self, es):
        a, m = self.a, self.m
        LW, RI = self.w.rw.LocalWake, self.w.i.ReviewWebhookIngress
        og, op_, orc, oin = a.guard, LW.poll, LW.receive, RI.ingest_webhook

        def guard(*args, **kw):
            res = og(*args, **kw)
            self.ev.append(('guard', list(named(og, *args, **kw).values()), res))
            return res

        def poll(lw):
            self.ev.append(('poll', lw, None))
            if self.fault:
                def boom(*_a, **_k):
                    self.fstate = self.apistate()
                    raise RuntimeError('fault')
                with mock.patch.object(lw.store, '_read_tx', side_effect=boom) as mk:
                    try:
                        r = op_(lw)
                    finally:
                        self.hits += mk.call_count
            else:
                r = op_(lw)
            self.ev.append(('ret', lw, r, lw.stopped))
            return r

        def receive(lw, event):
            self.ev.append(('receive', lw, event))
            r = orc(lw, event)
            self.ev.append(('ret', lw, r, lw.stopped))
            return r

        def ingest(st, **event):
            self.ev.append(('ingest', st, event))
            return oin(st, **event)

        targets = [(a, 'guard', guard), (LW, 'poll', poll), (LW, 'receive', receive),
                   (RI, 'ingest_webhook', ingest)]
        if getattr(m, 'guard', None) is og:
            targets.append((m, 'guard', guard))
        for obj, n, f in targets:
            es.enter_context(mock.patch.object(obj, n, f))

    def ingress(self, es):
        RI = self.w.i.ReviewWebhookIngress
        for n in FIELDS:
            def spy(st, *args, _o=getattr(RI, n), _n=n, **kw):
                i, d = len(self.ev), named(_o, st, *args, **kw)
                d.pop(next(iter(d)))
                self.ev.append((_n, d, None, None, st))
                r = _o(st, *args, **kw)
                f = None if r is None else copy.deepcopy({k: getattr(r, k, Fail) for k in FIELDS[_n]})
                self.ev[i] = (_n, d, f, self.posts(), st)
                return r
            es.enter_context(mock.patch.object(RI, n, spy))

    def begin(self):
        self.ev = []
        r0, s0 = self.inspect(), self.snap()
        self.api0 = s0['api']
        return r0, s0, len(self.vlog), len(self.flog)

    def quiet(self, s0, nv, nf):
        s1 = self.snap()
        d, api = self.diff(s0, s1)
        ck(d == ZERO and not api and s1['db'] == s0['db'] and not self.ev
           and len(self.vlog) == nv and len(self.flog) == nf, 'unexpected effects')
        return self.inspect(), s1

    def rebuild(self):
        r0, s0, nv, nf = self.begin()
        k = self.k
        self.owner = self.m.ManualWake(self.p, self.b, k.config, k.environ, operator=self.op,
                                       verifier=self.vcb, **k.deps, enabled=True, fresh=self.fcb)
        r1, s1 = self.quiet(s0, nv, nf)
        ck(self.owner.stopped is True and r1.generation == r0.generation, 'rebuild must be closed')
        self.log(gen=r1.generation, op='R', stopped=self.owner.stopped, **self.hist(s1))

    def recover(self, gen):
        r0, s0, nv, nf = self.begin()
        q = self.owner.request()
        ck(q.binding == self.b and q.identity == self.ident and q.generation == r0.generation, 'request')
        ok = self.owner.recover(self.op, q)
        r1, s1 = self.quiet(s0, nv + 1, nf)
        ck(ok is True and self.vlog[nv] is q and self.owner.stopped is False
           and r1.generation == r0.generation + 1 == gen, 'recovery')
        self.log(gen=r1.generation, op='M', granted=ok, stopped=self.owner.stopped,
                 control='generation+1', data='unchanged', **self.hist(s1))
        return int(ok is True)

    def seed(self, sc, st):
        r0, s0, nv, nf = self.begin()
        self.s.record_poll(binding=self.b, pr_number=1, snapshot_generation=1, disposition='eligible',
                           base_sha=self.A, head_sha=self.B, central_seen=sc, target_seen=st)
        self.seeded = (int(sc), int(st))
        self.latest = dict(pr_number=1, snapshot_generation=1, base_sha=self.A, head_sha=self.B,
                           disposition='eligible', central_seen=int(sc), target_seen=int(st), conflicted=0)
        s1 = self.snap()
        d, api = self.diff(s0, s1)
        ck(d == ZERO and not api and not self.ev and len(self.flog) == nf
           and s1['db']['deliveries'] == s0['db']['deliveries']
           and self.inspect().generation == r0.generation, 'seed effects')
        self.log(gen=r0.generation, op='seed', **self.hist(s1, d))

    def check_fresh(self, nf, ev, store):
        A, B, C, did, seq = self.A, self.B, self.C, ev['delivery_id'], self.ev
        b, pr, base, head, n, d, pulls, fn = self.flog[nf]
        ck(b == self.b and fn == self.w.c.TARGET and (pr, base, head, n, d) == (1, A, C, 2, did), 'fresh request')
        cur = self.pull_state(pulls)
        ck(cur == (1, 'open', False, A, C) and type(cur[2]) is bool, 'fresh candidate')
        ck(self.seeded is not None and [e[0] for e in seq].count('record_poll') == 1, 'refresh record count')
        sc, st = (bool(x) for x in self.seeded)
        fi = first(seq, lambda e: e[0] == 'fresh', 'fresh event')

        def lat(e, gen, hd, c, t):
            f = e[2]
            return (e[0] == 'get_latest_poll' and e[1].get('pr_number') == 1 and f is not None
                    and f == dict(pr_number=1, snapshot_generation=gen, base_sha=A, head_sha=hd,
                                  disposition='eligible', central_seen=c, target_seen=t, conflicted=False)
                    and all(type(f[k]) is bool for k in LP[5:]))

        def obs(e, status, gen):
            f = e[2]
            if e[0] != 'get_observation' or f is None or (e[1].get('pr_number'), e[1].get('base_sha'),
                                                           e[1].get('head_sha')) != (1, A, C):
                return False
            ok = (f['status'] == status and (f['pr_number'], f['base_sha'], f['head_sha']) == (1, A, C)
                  and type(f['poll_generation']) is int and f['poll_generation'] == gen
                  and isinstance(f['delivery_ids'], (list, tuple, set, frozenset)) and did in f['delivery_ids'])
            return ok and (status != 'observed_match'
                           or all(f[k] is False for k in ('suppressed', 'seen_central', 'seen_target')))

        pre = seq[:fi]
        ck(any(obs(e, 'stale', 1) for e in pre) and any(lat(e, 1, B, sc, st) for e in pre), 'state before fresh')
        ri = first(seq, lambda e: e[0] == 'record_poll', 'refresh record_poll', fi)
        mid = seq[fi + 1:ri]
        ck(any(obs(e, 'stale', 1) for e in mid) and any(lat(e, 1, B, sc, st) for e in mid), 'recheck before write')
        kw, rr = seq[ri][1], seq[ri][2]
        ck(kw == dict(binding=self.b, pr_number=1, snapshot_generation=2, disposition='eligible',
                      base_sha=A, head_sha=C, central_seen=False, target_seen=False)
           and kw['central_seen'] is False and kw['target_seen'] is False and seq[ri][3] == 0, 'refresh record')
        ck(rr == dict(outcome='updated', conflicted=False, pr_number=1, snapshot_generation=2, base_sha=A,
                      head_sha=C, disposition='eligible') and rr['conflicted'] is False, 'refresh result')
        li = first(seq, lambda e: lat(e, 2, C, False, False), 'latest reread', ri + 1)
        mi = first(seq, lambda e: obs(e, 'observed_match', 2), 'matched observation', li + 1)
        ck(seq[li][3] == 0 and seq[mi][3] == 0, 'progress before observation')

    def entry(self, kind, head=None, *, closed=False, fault=False, status=None, eff=None, fresh=0):
        w, h = self.w, self.h
        head = head or self.B
        pc_c, pc_t = f'/repos/{w.c.hub.HUB}/check-runs', f'/repos/{w.c.TARGET}/check-runs'
        ev = None
        if kind == 'H':
            with mock.patch.object(w.c, 'HEAD', self.C) if head == self.C else contextlib.nullcontext():
                ev = w._event(self.b, 'opened')
            ck(isinstance(ev, dict) and 'delivery_id' in ev and all(ev is not e for e in self.events), 'event')
            self.events.append(ev)
        r0, s0, nv, nf = self.begin()
        self.fault, self.hits, self.fstate = fault, 0, None
        try:
            with contextlib.ExitStack() as es:
                if kind == 'H':
                    self.ingress(es)
                r = self.owner.poll() if kind == 'P' else self.owner.receive(ev)
                osp = self.owner.stopped
        finally:
            self.fault = False
        if fresh:
            self.latest = dict(pr_number=1, snapshot_generation=2, base_sha=self.A, head_sha=self.C,
                               disposition='eligible', central_seen=0, target_seen=0, conflicted=0)
        s1, r1 = self.snap(), self.inspect()
        st, sp = outcome(r, osp)
        d, api = self.diff(s0, s1)
        nfr = len(self.flog) - nf
        kinds = [e[0] for e in self.ev]
        gets = [p for x, p in api if x == GET]
        posts = [p for x, p in api if x == POST]
        patches = [p for x, p in api if x == PATCH]
        rb = sum('/check-runs/' in p for p in gets)
        db0, db1 = s0['db'], s1['db']
        new = db1['deliveries'][len(db0['deliveries']):]
        ck(r1.generation == r0.generation and len(self.vlog) == nv, 'record or verifier moved')
        ck(not h.memory.unread_writes, 'unread writes')
        ck(sp is self.owner.stopped, 'owner stopped flag')
        route = None
        if closed:
            ck((st, sp) == ('stopped', True) and not self.ev and not nfr and not api
               and d == ZERO and db1 == db0, 'closed entry acted')
        else:
            ck(kinds[:2] == ['guard', 'poll' if kind == 'P' else 'receive'] and kinds[-1] == 'ret'
               and kinds.count('guard') == 1 and kinds.count('ret') == 1
               and kinds.count('poll') + kinds.count('receive') == 1
               and kinds.count('fresh') == nfr, 'call order')
            args, store = self.ev[0][1], self.ev[0][2]
            ck(len(args) == 4 and Path(args[0]) == self.p and args[1] == self.b
               and args[2].identity == self.ident and args[2].generation == r0.generation, 'guard args')
            route = args[3]
            ck(type(route) is str and route == kind, 'guard route')
            ck(store is not self.s and all(store is not x for x in self.stores), 'guard store reuse')
            self.stores.append(store)
            lw = self.ev[1][1]
            ck(lw.store is store and lw.fresh is self.fcb and self.ev[-1][1] is lw, 'F2 wiring')
            ck(outcome(self.ev[-1][2], self.ev[-1][3]) == (st, sp) and lw.stopped is sp, 'F2 outcome')
            ing = [e for e in self.ev if e[0] == 'ingest']
            if kind == 'H':
                ck(self.ev[1][2] == ev and len(ing) == 1 and ing[0][1] is store and ing[0][2] == ev
                   and all(e[4] is store for e in self.ev if e[0] in FIELDS), 'ingest')
            else:
                ck(not ing, 'poll ingested')
            if fault:
                ck(self.hits == 1 and self.fstate is not None and self.fstate[0] >= 1 and self.fstate[1] == 0
                   and (st, sp) == ('stopped', True) and self.owner.stopped is True
                   and lw.stopped is True, 'fault stop')
                ck(not posts and not patches and d == ZERO and db1 == db0 and not nfr, 'fault effects')
            else:
                ck(self.hits == 0 and st == status and sp is False, 'healthy outcome')
                ck(len(new) == (kind == 'H'), 'delivery count')
                if new:
                    ck((new[0]['delivery_id'], new[0]['base_sha'], new[0]['head_sha'])
                       == (ev['delivery_id'], self.A, head), 'delivery row')
                ck((db1['latest_polls'] == db0['latest_polls']) is (not fresh), 'latest_polls rewritten')
                ck(nfr == fresh and kinds.count('record_poll') == (nfr if kind == 'H' else 0), 'fresh count')
                if nfr:
                    self.check_fresh(nf, ev, store)
                if eff == 'zero':
                    ck(d == ZERO and not posts and not patches, 'zero effect')
                else:
                    key = w.i.compute_pair_keys(self.b.full_name, self.A, head)[0]
                    nl, nr = s1['led'][-1], s1['rec'][-1]
                    ck(d == FULL and posts == [pc_c, pc_t], 'full effect')
                    ck(nl.get('external_id') == key and nr.get('external_id') == f'{self.A}:{head}', 'new keys')
                    ck('id' in nl and 'id' in nr and nl['id'] not in [x.get('id') for x in s0['led']]
                       and nr['id'] not in [x.get('id') for x in s0['rec']], 'new ids')
                    ck(patches and all(p == f'{pc_t}/{nr["id"]}' for p in patches), 'patch target')
        self.log(gen=r1.generation, op=kind, route=route if isinstance(route, str) else type(route).__name__,
                 status=st, stopped=sp, f2=kinds.count('poll') + kinds.count('receive'),
                 ingest=kinds.count('ingest'), get=f'{len(gets) - rb}/{rb}',
                 post=f'{posts.count(pc_c)}/{posts.count(pc_t)}', patch=len(patches), fresh=nfr,
                 refresh=kinds.count('record_poll'), hits=self.hits,
                 fault_get=self.fstate[0] if self.fstate else '-', **self.hist(s1, d))
        return None if closed or fault else int(d == FULL)

    def run(self):
        w, a, m, ci, neg = self.w, self.a, self.m, self.ci, self.neg
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as es:
            self.h, self.b, self.s, self.k = w._setup(tmp, True)
            self.p = Path(tmp) / 'x.db'
            ck(a.provision(self.p, self.b) is None, 'provision')
            r = a.inspect_record(self.p, self.b)
            self.ident = r.identity
            ck(type(r.generation) is int and r.generation == 0, 'initial generation')
            s = self.snap()
            ck(not s['led'] and not s['rec'] and all(not s['db'][t] for t in TABLES), 'initial data')
            self.keys = tuple(w.i.compute_pair_keys(self.b.full_name, self.A, self.B))
            self.op = m.Operator()
            self.spies(es)
            uni = ci in (1, 2) and not (neg and ci == 1)
            self.rebuild()
            self.recover(1)
            if uni:
                self.seed(ci == 1, ci == 2)
            elif ci == 3:
                self.entry('P', status='complete', eff='full')
            elif ci == 4:
                self.entry('H', status='complete', eff='full')
            self.entry('P', fault=True)
            self.entry('P', closed=True)
            self.entry('H', closed=True)
            self.rebuild()
            dg = [self.recover(2)]
            dg.append(self.entry('P', status='complete', eff='zero' if uni or ci > 2 else 'full'))
            dg.append(self.entry('H', status='deferred' if uni else 'complete', eff='zero'))
            self.h.memory.pulls[w.c.TARGET] = [w.c.pull(1, self.C)]
            fr = int(uni)
            for i, kind in enumerate('PH' if ci in (1, 3) else 'HP'):
                dg.append(self.entry(kind, self.C, status='complete', eff='full' if i == 0 else 'zero',
                                     fresh=fr if kind == 'H' else 0))
            self.rebuild()
            self.recover(3)
            self.entry('P', self.C, status='complete', eff='zero')
            self.entry('H', self.C, status='complete', eff='zero')
            return dg


def main():
    ap = argparse.ArgumentParser(description='offline synthetic history trace')
    ap.add_argument('history', nargs='?', choices=['history'])
    neg = ap.parse_args().history == 'history'
    with contextlib.redirect_stdout(sys.stderr):
        import check_review_wake as w
        import closed_record as a
        import manual_wake as m
        digits = []
        for ci in (1, 2, 3, 4):
            dg = Case(w, a, m, ci, neg).run()
            ck(len(dg) == 5 and all(x in (0, 1) for x in dg), 'digit shape')
            digits += dg
    OUT.write(''.join(map(str, digits)) + '\n')
    OUT.flush()


if __name__ == '__main__':
    main()
