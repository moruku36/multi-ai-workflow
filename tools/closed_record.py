import hashlib, json, os, sqlite3, uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
import review_webhook_ingress as i

MAXG = 2**63 - 1
LIMIT = 256
VERSION = 1
MARK = 'closed_record_marker'
COLS = ('k', 'identity', 'installation_id', 'repository_id', 'full_name', 'path',
        'version', 'lim', 'generation', 'token', 'checksum')
TYPES = (int, str, int, int, str, str, int, int, int, str, str)


class _Store(i.ReviewWebhookIngress):
    def _init_store(self):
        with self._read_tx() as c:
            self._verify_binding(c)


def _ident(x):
    if type(x) is not str or str(uuid.UUID(x)) != x:
        raise ValueError('identity')
    return x


def _gen(g):
    if type(g) is not int or not 0 <= g <= MAXG:
        raise ValueError('generation')
    return g


@dataclass(frozen=True)
class Record:
    identity: str
    generation: int

    def __post_init__(self):
        _ident(self.identity)
        _gen(self.generation)


def side_path(p):
    return p.with_name(p.name + '.closed')


def _connect(q):
    c = sqlite3.connect('file:' + quote(str(q)) + '?mode=rw', uri=True, isolation_level=None)
    c.execute('PRAGMA synchronous=FULL')
    return c


def _open(p, b):
    if not isinstance(p, Path) or not p.is_absolute() or type(b) is not i.RepositoryBinding:
        raise ValueError('arguments')
    if not p.is_file():
        raise FileNotFoundError(p)
    s = _Store(p, b)
    if s._db_path != p or s.binding != b:
        raise ValueError('pin')
    return s


def _sum(v):
    return hashlib.sha256(json.dumps(list(v), separators=(',', ':')).encode()).hexdigest()


def _row(p, b, ident, g, token):
    v = (1, ident, b.installation_id, b.repository_id, b.full_name, str(p), VERSION, LIMIT, g, token)
    return v + (_sum(v),)


def _ingress(s, write):
    with (s._write_tx() if write else s._read_tx()) as c:
        s._verify_binding(c)
        if [tuple(r) for r in c.execute('PRAGMA integrity_check').fetchall()] != [('ok',)]:
            raise ValueError('ingress integrity')
        rows = [tuple(r) for r in c.execute(f'SELECT k, identity FROM {MARK}').fetchall()]
        if len(rows) != 1 or rows[0][0] != 1:
            raise ValueError('marker')
        if write:
            c.execute(f'UPDATE {MARK} SET identity=identity WHERE k=1')
        n = c.execute('SELECT count(*) FROM deliveries').fetchone()[0]
    if type(n) is not int:
        raise ValueError('count')
    return _ident(rows[0][1]), n


def _side_read(p, b, ident):
    c = _connect(side_path(p))
    try:
        if c.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('sidecar integrity')
        if c.execute('SELECT name FROM sqlite_master').fetchall() != [('closed',)]:
            raise ValueError('sidecar schema')
        rows = c.execute(f'SELECT {",".join(COLS)} FROM closed').fetchall()
    finally:
        c.close()
    if len(rows) != 1:
        raise ValueError('singleton')
    r = rows[0]
    if any(type(x) is not t for x, t in zip(r, TYPES)):
        raise ValueError('types')
    _gen(r[8])
    if r != _row(p, b, ident, r[8], r[9]):
        raise ValueError('sidecar mismatch')
    return Record(ident, r[8]), r[9]


def _commit(p, b, ident, old, tok, g):
    new_tok = uuid.uuid4().hex
    if new_tok == tok:
        raise ValueError('token')
    c = _connect(side_path(p))
    try:
        c.execute('BEGIN IMMEDIATE')
        if c.execute('SELECT generation, token FROM closed').fetchall() != [(old.generation, tok)]:
            raise ValueError('changed')
        v = _row(p, b, ident, g, new_tok)
        if c.execute('UPDATE closed SET generation=?, token=?, checksum=? WHERE k=1', v[8:]).rowcount != 1:
            raise ValueError('update')
        c.execute('COMMIT')
    finally:
        if c.in_transaction:
            c.execute('ROLLBACK')
        c.close()
    rec, t = _side_read(p, b, ident)
    if rec != Record(ident, g) or t != new_tok:
        raise ValueError('readback')
    return rec


def provision(p, b):
    s = _open(p, b)
    q = side_path(p)
    with s._read_tx() as c:
        s._verify_binding(c)
        for t in ('deliveries', 'latest_polls', 'consumed_pairs'):
            if c.execute(f'SELECT count(*) FROM {t}').fetchone()[0] != 0:
                raise ValueError('nonempty')
        if c.execute('SELECT count(*) FROM sqlite_master WHERE name=?', (MARK,)).fetchone()[0] != 0:
            raise ValueError('marked')
    if os.path.lexists(q):
        raise FileExistsError(q)
    os.close(os.open(q, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    ident = str(uuid.uuid4())
    c = _connect(q)
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute('CREATE TABLE closed(k INTEGER PRIMARY KEY CHECK(k=1), identity TEXT NOT NULL, '
                  'installation_id INTEGER NOT NULL, repository_id INTEGER NOT NULL, full_name TEXT NOT NULL, '
                  'path TEXT NOT NULL, version INTEGER NOT NULL, lim INTEGER NOT NULL, '
                  'generation INTEGER NOT NULL, token TEXT NOT NULL, checksum TEXT NOT NULL) STRICT')
        c.execute(f'INSERT INTO closed VALUES ({",".join("?" * 11)})', _row(p, b, ident, 0, uuid.uuid4().hex))
        c.execute('COMMIT')
    finally:
        if c.in_transaction:
            c.execute('ROLLBACK')
        c.close()
    with s._write_tx() as c:
        s._verify_binding(c)
        c.execute(f'CREATE TABLE {MARK}(k INTEGER PRIMARY KEY CHECK(k=1), identity TEXT NOT NULL) STRICT')
        c.execute(f'INSERT INTO {MARK} VALUES (1, ?)', (ident,))
    if inspect_record(p, b) != Record(ident, 0):
        raise ValueError('provision readback')


def inspect_record(p, b):
    s = _open(p, b)
    ident, _ = _ingress(s, False)
    return _side_read(p, b, ident)[0]


def advance(p, b, record):
    if type(record) is not Record:
        raise TypeError('record')
    s = _open(p, b)
    ident, n = _ingress(s, True)
    cur, tok = _side_read(p, b, ident)
    if cur != record or n >= LIMIT or cur.generation >= MAXG:
        raise ValueError('advance denied')
    return _commit(p, b, ident, cur, tok, cur.generation + 1)


def guard(p, b, record, route):
    if type(record) is not Record or type(route) is not str or route not in ('P', 'H'):
        raise TypeError('guard arguments')
    s = _open(p, b)
    ident, n = _ingress(s, True)
    cur, tok = _side_read(p, b, ident)
    if cur != record or cur.generation < 1 or n >= LIMIT - (route == 'H'):
        raise ValueError('guard denied')
    _commit(p, b, ident, cur, tok, cur.generation)
    return s
