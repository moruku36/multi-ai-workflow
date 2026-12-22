import sys
sys.dont_write_bytecode = True
import contextlib, inspect, json, os, pathlib, signal, sqlite3, tempfile, time
from unittest import mock
import check_review_wake as w, closed_record as a
from durable_wake import DurableWake

if sys.flags.optimize:
    raise SystemExit('refusing -O')
ARG = sys.argv[1:]
if ARG not in ([], ['bad-P'], ['bad-H']):
    raise SystemExit('usage: interruption.py [bad-P|bad-H]')
BAD = ARG[0][4:] if ARG else None
LW = w.rw.LocalWake
METH = {'P': 'poll', 'H': 'receive'}


def ro(path):
    return contextlib.closing(sqlite3.connect(pathlib.Path(path).as_uri() + '?mode=ro', uri=True))


def zero(h, p, calls):
    with ro(p) as c:
        for t in ('deliveries', 'latest_polls', 'consumed_pairs'):
            assert c.execute(f'SELECT * FROM {t}').fetchall() == [], t
    got = (len(h.ledger()), len(h.receipts()), h.api.call_count, h.sources.call_count,
           h.lanes.call_count, len(calls))
    assert got == (0,) * 6, got


def closed(p):
    with ro(a.side_path(p)) as c:
        rows = c.execute('SELECT generation,token FROM closed').fetchall()
    assert len(rows) == 1, len(rows)
    g, t = rows[0]
    assert g == 1 and type(t) is str and t
    return g, t


def call(d, route, ev=None):
    return d.poll() if route == 'P' else d.receive(ev)


def child(wfd, route, p, b, k, h, adapter, calls, rec0):
    d = DurableWake(p, b, k.config, k.environ, enabled=True, fresh=adapter, **k.deps)
    assert d.stopped is True
    zero(h, p, calls)
    lease = a.advance(p, b, a.inspect_record(p, b))
    g0, t0 = closed(p)
    assert (lease.identity, lease.generation) == (rec0.identity, 1)
    ev = w._event(b, 'opened') if route == 'H' else None
    real, st = a.guard, {'n': 0}

    def spy(*x, **y):
        st['n'] += 1
        assert st['n'] == 1
        assert list(inspect.signature(real).bind(*x, **y).arguments.values()) == [p, b, lease, route]
        assert d.stopped is True and closed(p) == (g0, t0)
        st['store'] = real(*x, **y)
        st['g1'], st['t1'] = closed(p)
        assert st['t1'] != t0
        return st['store']

    def trap(name):
        def f(self, *x, **y):
            try:
                assert name == METH[route]
                assert not y and (x == () if route == 'P' else len(x) == 1 and x[0] is ev)
                assert st['n'] == 1 and self.store is st['store'] and self.fresh is adapter
                assert d.stopped is True and closed(p) == (st['g1'], st['t1'])
                r = a.inspect_record(p, b)
                assert (r.identity, r.generation) == (rec0.identity, 1)
                zero(h, p, calls)
                msg = json.dumps(dict(phase='returned' if BAD == route else 'entry', pid=os.getpid(),
                                      route=route, pre=t0, post=st['t1'],
                                      gen_pre=g0, gen_post=st['g1'])).encode()
                assert len(msg) < 1024
                n = os.write(wfd, msg)
            except BaseException:
                os._exit(7)
            os._exit(37 if n == len(msg) else 8)
        return f

    d._lease = lease
    with mock.patch.object(a, 'guard', spy), mock.patch.object(LW, 'poll', trap('poll')), \
            mock.patch.object(LW, 'receive', trap('receive')):
        call(d, route, ev)
    os._exit(5)


def run(route):
    with tempfile.TemporaryDirectory() as tmp:
        h, b, s, k = w._setup(tmp, True)
        p = s._db_path
        assert isinstance(p, pathlib.Path) and p.is_absolute()
        a.provision(p, b)
        rec0 = a.inspect_record(p, b)
        assert type(rec0.identity) is str and rec0.generation == 0
        calls = []

        def adapter(*x, **y):
            calls.append((x, y))
        zero(h, p, calls)
        sys.stdout.flush()
        rfd, wfd = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(rfd)
                signal.signal(signal.SIGALRM, signal.SIG_DFL)
                signal.setitimer(signal.ITIMER_REAL, 6)
                child(wfd, route, p, b, k, h, adapter, calls, rec0)
            finally:
                os._exit(4)
        os.close(wfd)
        try:
            end = time.monotonic() + 8
            while True:
                q, status = os.waitpid(pid, os.WNOHANG)
                if q:
                    break
                if time.monotonic() > end:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    raise AssertionError('child timeout')
                time.sleep(0.02)
            data = b''
            while chunk := os.read(rfd, 1024):
                data += chunk
                assert len(data) < 1024
        finally:
            os.close(rfd)
        code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
        rc = json.loads(data) if data else {}
        print(f'route={route} pid={pid} exit={code} phase={rc.get("phase")}', flush=True)
        assert q == pid and os.WIFEXITED(status) and code == 37, code
        assert rc.get('phase') == 'entry', 'wrong-phase'
        assert set(rc) == {'phase', 'pid', 'route', 'pre', 'post', 'gen_pre', 'gen_post'}
        assert rc['pid'] == pid and rc['route'] == route and rc['gen_pre'] == rc['gen_post'] == 1
        assert all(type(rc[x]) is str and rc[x] for x in ('pre', 'post')) and rc['pre'] != rc['post']

        def durable():
            r = a.inspect_record(p, b)
            assert (r.identity, r.generation) == (rec0.identity, 1)
            assert closed(p) == (1, rc['post'])
            zero(h, p, calls)
        durable()
        seen = []

        def no(tag):
            def f(*x, **y):
                seen.append(tag)
                raise AssertionError(tag)
            return f
        with mock.patch.object(a, 'guard', no('guard')), mock.patch.object(LW, 'poll', no('poll')), \
                mock.patch.object(LW, 'receive', no('receive')):
            d = DurableWake(p, b, k.config, k.environ, enabled=True, fresh=adapter, **k.deps)
            assert d.stopped is True
            res = {}
            for rt in 'PH':
                res[rt] = call(d, rt, w._event(b, 'opened') if rt == 'H' else None)
                assert type(res[rt]) is str and res[rt] == 'stopped' and d.stopped is True
                durable()
        assert seen == [], seen
        print(f'route={route} token_changed=True zero=True reboot P={res["P"]} H={res["H"]}', flush=True)


for r in 'PH':
    run(r)
print('ok', flush=True)
