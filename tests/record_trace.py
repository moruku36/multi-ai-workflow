import contextlib, hashlib, os, shutil, sqlite3, sys, tempfile
from pathlib import Path
import review_webhook_ingress as i
import closed_record as cr

B = i.RepositoryBinding(42, 1, 'org/repo')
E = (ValueError, TypeError, sqlite3.Error, i.IngressError, OSError)
MODE = sys.argv[1] if len(sys.argv) == 2 else None
if len(sys.argv) > 2 or MODE not in (None, 'stale', 'limit'):
    raise SystemExit(2)
K = [0]


def raw(p, sql, args=()):
    c = sqlite3.connect(p)
    try:
        with c:
            return c.execute(sql, args).fetchall()
    finally:
        c.close()


def add_rows(p, n):
    rows = []
    for _ in range(n):
        K[0] += 1
        k = K[0]
        rows.append((f'dlv-{k}', 1700000000 + k, hashlib.sha256(str(k).encode()).hexdigest(), k,
                     f'{k:040x}', f'{k + 1:040x}', 'opened', 0))
    c = sqlite3.connect(p)
    with c:
        c.executemany('INSERT INTO deliveries(delivery_id,first_seen_at,payload_digest,pr_number,'
                      'base_sha,head_sha,action,conflicted) VALUES (?,?,?,?,?,?,?,?)', rows)
    c.close()


def rejected(fn, *a):
    try:
        fn(*a)
    except E:
        return True
    return False


@contextlib.contextmanager
def patch(obj, name, val):
    old = getattr(obj, name)
    setattr(obj, name, val)
    try:
        yield
    finally:
        setattr(obj, name, old)


class Faulty:
    def __init__(s, c, trig, after):
        s.c, s.trig, s.after = c, trig, after

    def __getattr__(s, n):
        return getattr(s.c, n)

    def execute(s, q, *a):
        hit = q.startswith(s.trig)
        if hit and not s.after:
            raise sqlite3.OperationalError('injected')
        r = s.c.execute(q, *a)
        if hit:
            raise OSError('injected lost response')
        return r


def conn_fault(trig, after=False):
    orig = cr._connect
    return patch(cr, '_connect', lambda q: Faulty(orig(q), trig, after))


@contextlib.contextmanager
def bad_tx(self):
    raise sqlite3.OperationalError('injected write_tx')
    yield


def fixture(d):
    p = Path(d).resolve() / 'ingress.db'
    i.ReviewWebhookIngress(p, B)
    cr.provision(p, B)
    r0 = cr.inspect_record(p, B)
    r1 = cr.advance(p, B, r0)
    assert r0.generation == 0 and r1.generation == 1 and cr.inspect_record(p, B) == r1
    return p, r1


def g3(k):
    with tempfile.TemporaryDirectory() as d:
        p, r1 = fixture(d)
        q = cr.side_path(p)
        if k <= 7:
            if k == 1:
                q.unlink()
            elif k == 2:
                os.truncate(q, 100)
            elif k == 3:
                raw(p, f'DROP TABLE {cr.MARK}')
            elif k == 4:
                for f in (p, Path(f'{p}-wal'), Path(f'{p}-shm'), Path(f'{p}-journal')):
                    f.unlink(missing_ok=True)
                i.ReviewWebhookIngress(p, B)
            elif k == 5:
                (Path(d) / 'o').mkdir()
                p2 = Path(d).resolve() / 'o' / 'ingress.db'
                i.ReviewWebhookIngress(p2, B)
                cr.provision(p2, B)
                shutil.copyfile(cr.side_path(p2), q)
            if k <= 5:
                assert rejected(cr.inspect_record, p, B)
            else:
                assert cr.inspect_record(p, B) == r1
            ctx = (patch(cr._Store, '_write_tx', bad_tx) if k == 6
                   else conn_fault('COMMIT') if k == 7 else contextlib.nullcontext())
            with ctx:
                out = rejected(cr.advance, p, B, r1)
            if k <= 5:
                assert rejected(cr.inspect_record, p, B)
            else:
                assert cr.inspect_record(p, B) == r1
            if k in (1, 4):
                assert rejected(cr.provision, p, B)
            if k == 1:
                assert not q.exists()
        else:
            if k == 10:
                q.unlink()
            ctx = (conn_fault('PRAGMA integrity_check') if k == 8
                   else conn_fault('UPDATE') if k == 9 else contextlib.nullcontext())
            with ctx:
                out = rejected(cr.guard, p, B, r1, 'H' if k == 9 else 'P')
            if k == 10:
                assert rejected(cr.inspect_record, p, B) and not q.exists()
            else:
                assert cr.inspect_record(p, B) == r1
        return '2' if out else '1'


def seq():
    L2, L3 = [], []
    with tempfile.TemporaryDirectory() as d:
        p = Path(d).resolve() / 'ingress.db'
        i.ReviewWebhookIngress(p, B)
        tables = "SELECT name FROM sqlite_master WHERE type='table'"
        base = {x[0] for x in raw(p, tables)}
        cr.provision(p, B)
        r = {0: cr.inspect_record(p, B)}
        assert r[0].generation == 0

        def step(fn, *a):
            try:
                out, dg = fn(p, B, *a), '1'
            except E:
                out, dg = None, '2'
            L2.append(dg)
            L3.append(str(cr.inspect_record(p, B).generation))
            return out

        step(cr.guard, r[0], 'P')
        r[1] = step(cr.advance, r[0])
        step(cr.guard, r[1], 'P')
        step(cr.guard, r[1], 'H')
        step(cr.advance, r[0])
        step(cr.guard, r[1] if MODE == 'stale' else r[0], 'P')
        r[2] = step(cr.advance, r[1])
        step(cr.guard, r[1], 'H')
        add_rows(p, 254)
        step(cr.guard, r[2], 'H')
        add_rows(p, 1)
        step(cr.guard, r[2], 'P' if MODE == 'limit' else 'H')
        step(cr.guard, r[2], 'P')
        r[3] = step(cr.advance, r[2])
        add_rows(p, 1)
        step(cr.advance, r[3])
        step(cr.guard, r[3], 'P')
        assert {x[0] for x in raw(p, tables)} - base == {cr.MARK}
        assert raw(cr.side_path(p), 'SELECT name FROM sqlite_master') == [('closed',)]
    return ''.join(L2), ''.join(L3)


def extras():
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d).resolve()
        m = dd / 'missing.db'
        z = cr.Record('00000000-0000-0000-0000-000000000000', 0)
        assert rejected(cr.inspect_record, m, B) and rejected(cr.provision, m, B)
        assert rejected(cr.advance, m, B, z) and rejected(cr.guard, m, B, z, 'P')
        assert not m.exists() and not cr.side_path(m).exists()
        (dd / 'n').mkdir()
        n = dd / 'n' / 'ingress.db'
        i.ReviewWebhookIngress(n, B)
        add_rows(n, 1)
        assert rejected(cr.provision, n, B) and not cr.side_path(n).exists()
        (dd / 'a').mkdir()
        p, r1 = fixture(dd / 'a')
        assert rejected(cr.Record, r1.identity, True) and rejected(cr.Record, r1.identity, 2**63)
        with conn_fault('COMMIT', True):
            assert rejected(cr.advance, p, B, r1)
        r2 = cr.inspect_record(p, B)
        assert r2.generation == 2
        orig, calls = cr._side_read, []

        def flaky(*a):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError('injected readback')
            return orig(*a)

        with patch(cr, '_side_read', flaky):
            assert rejected(cr.advance, p, B, r2)
        r3 = cr.inspect_record(p, B)
        assert r3.generation == 3
        with conn_fault('COMMIT', True):
            assert rejected(cr.guard, p, B, r3, 'P')
        assert cr.inspect_record(p, B) == r3
        assert raw(cr.side_path(p), 'SELECT name FROM sqlite_master') == [('closed',)]
        raw(cr.side_path(p), 'UPDATE closed SET checksum=?', ('0' * 64,))
        assert rejected(cr.inspect_record, p, B) and rejected(cr.guard, p, B, r3, 'P')


extras()
l1 = ''.join(g3(k) for k in range(1, 11))
l2, l3 = seq()
sys.stdout.write(f'{l1}\n{l2}\n{l3}\n')
