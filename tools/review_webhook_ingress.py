"""Observation-only GitHub pull_request webhook ingress and poll reconciliation.

Limits:
- One immutable RepositoryBinding per SQLite DB file.
- Caller provides a trusted, preprovisioned private Linux/macOS dir, hard links, and DB continuity; owner, permissions, and symlink targets are unchecked.
- Init creates absent DB via private same-dir temp DB + atomic no-overwrite hard link (new instances cannot distinguish DB loss from first use); later ops do not recreate a missing DB.
- Checks only the 4 required table names and 1 matching binding row (refuses missing without repair); no full schema, row, or history integrity checks.
- No network/HTTP, credential reads, logging, review execution, queueing, leasing, approval, or reservation writes.
- Observations (including observed_match) are historical only, never authorization; observed_match may come solely from poll reconciliation, not post-delivery confirmation.
- Trusted poll input contract: caller ensures complete inventory, non-fork/public/default checks, creation/update cutoffs, current base/head tips, registration, and ledger/target reads; webhooks never shortcut poll eligibility.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Iterator

MAX_PAYLOAD_BYTES = 1024 * 1024
MIN_SECRET_BYTES = 16
DEFAULT_LOCK_TIMEOUT = 5.0
MAX_LOCK_TIMEOUT = 30.0
MAX_SQLITE_INT = (1 << 63) - 1

ALLOWED_PR_ACTIONS = frozenset(
    {
        "opened",
        "reopened",
        "synchronize",
        "ready_for_review",
        "converted_to_draft",
        "closed",
    }
)
POLL_DISPOSITIONS = frozenset(
    {"eligible", "closed", "draft", "excluded", "incomplete"}
)

RECEIPT_ACCEPT_NEW = "accept_new"
RECEIPT_DUPLICATE_NOOP = "duplicate_noop"
RECEIPT_QUARANTINE = "quarantine"

_HEX40_RE = re.compile(r"[0-9a-f]{40}")
_SIG_RE = re.compile(r"sha256=[0-9a-f]{64}")
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_FULL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class IngressError(Exception):
    """Base error for review webhook ingress; never carries raw input."""


class ValidationError(IngressError):
    """Input failed strict validation before any persistence."""


class BindingMismatchError(IngressError):
    """Repository or installation binding disagreed with immutable DB binding."""


class PersistenceError(IngressError):
    """SQLite persistence failed; never retried or treated as success."""


def _require_pos_int(value: object, field: str) -> int:
    if type(value) is not int or value <= 0 or value > MAX_SQLITE_INT:
        raise ValidationError(f"invalid {field}")
    return value


def _require_hex40(value: object, field: str) -> str:
    if type(value) is not str or not _HEX40_RE.fullmatch(value):
        raise ValidationError(f"invalid {field}")
    return value


def _require_full_name(value: object) -> str:
    if type(value) is not str or len(value) > 200 or not _FULL_NAME_RE.fullmatch(value) or any(p in (".", "..") for p in value.split("/", 1)):
        raise ValidationError("invalid full_name")
    return value


def _validate_db_path(db_path: str | os.PathLike[str]) -> Path:
    if isinstance(db_path, (bytes, bytearray)) or not isinstance(
        db_path, (str, os.PathLike)
    ):
        raise ValidationError("invalid db_path")
    raw = os.fspath(db_path)
    if (
        type(raw) is not str
        or not raw
        or "\x00" in raw
        or raw == ":memory:"
        or raw.startswith("file:")
    ):
        raise ValidationError("invalid db_path")
    return Path(os.path.abspath(raw))


def _reject_json_constant(_token: str) -> Any:
    raise ValidationError("invalid json constant")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValidationError("duplicate json key")
        obj[key] = val
    return obj


def _require_bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"invalid {field}")
    return value


def _require_bools(flags: dict[str, object]) -> None:
    for name, val in flags.items():
        _require_bool(val, name)


def admit(envelope: bool, signed: bool, document: bool, registered: bool, consistent: bool) -> bool:
    _require_bools(locals())
    return envelope and signed and document and registered and consistent


def decide_receipt(existing: bool, conflict: bool, same_digest: bool) -> str:
    _require_bools(locals())
    if conflict or (existing and not same_digest):
        return RECEIPT_QUARANTINE
    return RECEIPT_DUPLICATE_NOOP if existing else RECEIPT_ACCEPT_NEW


def suppressed(prior: bool, central: bool, target: bool) -> bool:
    _require_bools(locals())
    return prior or central or target


def consume(pair: bool, absent: bool, eligible: bool, central: bool, target: bool) -> str:
    _require_bools(locals())
    seen = suppressed(False, central, target)
    if pair:
        return "write" if seen else "keep"
    return "keep" if absent and not eligible and not seen else "reject"


def compute_pair_keys(
    repository_full_name: str, base_sha: str, head_sha: str
) -> tuple[str, str]:
    """Return exact (central_key, target_key) matching central hub polling."""
    repo = _require_full_name(repository_full_name)
    base = _require_hex40(base_sha, "base_sha")
    head = _require_hex40(head_sha, "head_sha")
    digest = hashlib.sha256(
        (repo.lower() + "\0" + base + "\0" + head).encode("utf-8")
    ).hexdigest()
    return f"central-v1:{digest}", f"{base}:{head}"


@dataclass(frozen=True, slots=True)
class RepositoryBinding:
    installation_id: int
    repository_id: int
    full_name: str

    def __post_init__(self) -> None:
        _require_pos_int(self.installation_id, "installation_id")
        _require_pos_int(self.repository_id, "repository_id")
        _require_full_name(self.full_name)


@dataclass(frozen=True, slots=True)
class WebhookReceiptResult:
    decision: str
    delivery_id: str
    pr_number: int
    base_sha: str
    head_sha: str
    action: str
    first_seen_at: int
    payload_digest: str
    conflicted: bool
    central_key: str
    target_key: str


@dataclass(frozen=True, slots=True)
class PollRecordResult:
    outcome: str
    pr_number: int
    snapshot_generation: int
    disposition: str
    base_sha: str | None
    head_sha: str | None
    conflicted: bool
    suppressed: bool


@dataclass(frozen=True, slots=True)
class PollSnapshot:
    pr_number: int
    snapshot_generation: int
    observed_at: int
    disposition: str
    base_sha: str | None
    head_sha: str | None
    central_seen: bool | None
    target_seen: bool | None
    conflicted: bool


@dataclass(frozen=True, slots=True)
class PairObservation:
    pr_number: int
    base_sha: str
    head_sha: str
    central_key: str
    target_key: str
    status: str
    delivery_ids: tuple[str, ...]
    receipt_count: int
    first_receipt_at: int | None
    has_conflicted_receipt: bool
    poll_generation: int | None
    poll_disposition: str | None
    poll_observed_at: int | None
    poll_conflicted: bool
    suppressed: bool
    seen_central: bool
    seen_target: bool
    observation_only: bool = True


_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS binding (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        installation_id INTEGER NOT NULL,
        repository_id INTEGER NOT NULL,
        full_name TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        delivery_id TEXT PRIMARY KEY,
        first_seen_at INTEGER NOT NULL,
        payload_digest TEXT NOT NULL,
        pr_number INTEGER NOT NULL,
        base_sha TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        action TEXT NOT NULL,
        conflicted INTEGER NOT NULL DEFAULT 0 CHECK (conflicted IN (0, 1))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_deliveries_pr_pair
    ON deliveries (pr_number, base_sha, head_sha)
    """,
    """
    CREATE TABLE IF NOT EXISTS latest_polls (
        pr_number INTEGER PRIMARY KEY,
        snapshot_generation INTEGER NOT NULL,
        observed_at INTEGER NOT NULL,
        disposition TEXT NOT NULL,
        base_sha TEXT,
        head_sha TEXT,
        central_seen INTEGER CHECK (central_seen IN (0, 1) OR central_seen IS NULL),
        target_seen INTEGER CHECK (target_seen IN (0, 1) OR target_seen IS NULL),
        conflicted INTEGER NOT NULL DEFAULT 0 CHECK (conflicted IN (0, 1))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS consumed_pairs (
        base_sha TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        central_key TEXT NOT NULL,
        target_key TEXT NOT NULL,
        first_consumed_at INTEGER NOT NULL,
        seen_central INTEGER NOT NULL DEFAULT 0 CHECK (seen_central IN (0, 1)),
        seen_target INTEGER NOT NULL DEFAULT 0 CHECK (seen_target IN (0, 1)),
        PRIMARY KEY (base_sha, head_sha)
    )
    """,
)
_REQUIRED_TABLES = frozenset(
    {"binding", "deliveries", "latest_polls", "consumed_pairs"}
)


class ReviewWebhookIngress:
    """Single-binding SQLite store for observation-only webhook and poll state."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        binding: RepositoryBinding,
        *,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    ) -> None:
        if not isinstance(binding, RepositoryBinding):
            raise ValidationError("invalid binding")
        if (
            type(lock_timeout) not in (int, float)
            or (type(lock_timeout) is float and not math.isfinite(lock_timeout))
            or lock_timeout <= 0
            or lock_timeout > MAX_LOCK_TIMEOUT
        ):
            raise ValidationError("invalid lock_timeout")
        self._db_path = _validate_db_path(db_path)
        self._db_uri = f"{self._db_path.as_uri()}?mode=rw"
        self._binding = binding
        self._lock_timeout = float(lock_timeout)
        self._lock_timeout_ms = max(1, int(round(self._lock_timeout * 1000)))
        self._init_store()

    @property
    def binding(self) -> RepositoryBinding:
        return self._binding

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_uri,
            uri=True,
            timeout=self._lock_timeout,
            isolation_level=None,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout = {self._lock_timeout_ms}")
        except sqlite3.Error:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise
        return conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        try:
            conn = self._open()
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except IngressError:
            if conn is not None and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        except (sqlite3.Error, OSError):
            if conn is not None and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise PersistenceError("database write failed") from None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        try:
            conn = self._open()
            conn.execute("BEGIN")
            yield conn
        except IngressError:
            raise
        except (sqlite3.Error, OSError):
            raise PersistenceError("database read failed") from None
        finally:
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _verify_binding(self, conn: sqlite3.Connection) -> None:
        """Verify required tables and immutable singleton binding inside a transaction."""
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not _REQUIRED_TABLES.issubset(tables):
            raise PersistenceError("incomplete database schema")
        rows = conn.execute(
            "SELECT singleton, installation_id, repository_id, full_name FROM binding"
        ).fetchall()
        if len(rows) != 1 or rows[0][0] != 1:
            raise PersistenceError("missing database binding")
        expected = (
            self._binding.installation_id,
            self._binding.repository_id,
            self._binding.full_name,
        )
        if tuple(rows[0][1:]) != expected:
            raise BindingMismatchError("immutable database binding mismatch")

    def _path_exists(self) -> bool:
        try:
            os.lstat(self._db_path)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            raise PersistenceError("database path inaccessible") from None

    def _create_new_store(self) -> bool:
        tmp_path: Path | None = None
        conn: sqlite3.Connection | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".rwi-init-",
                suffix=".tmp",
                dir=self._db_path.parent,
            )
            tmp_path = Path(tmp_name)
            os.close(fd)
            conn = sqlite3.connect(
                f"{tmp_path.as_uri()}?mode=rw",
                uri=True,
                timeout=self._lock_timeout,
                isolation_level=None,
            )
            conn.execute(f"PRAGMA busy_timeout = {self._lock_timeout_ms}")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("BEGIN IMMEDIATE")
            for stmt in _SCHEMA_SQL:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO binding (singleton, installation_id, repository_id, full_name) "
                "VALUES (1, ?, ?, ?)",
                (
                    self._binding.installation_id,
                    self._binding.repository_id,
                    self._binding.full_name,
                ),
            )
            conn.execute("COMMIT")
            conn.close()
            conn = None
            try:
                os.link(tmp_path, self._db_path)
            except FileExistsError:
                return False
            return True
        except (sqlite3.Error, OSError):
            if conn is not None and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise PersistenceError("database initialization failed") from None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _init_store(self) -> None:
        if not self._path_exists() and self._create_new_store():
            return
        with self._read_tx() as conn:
            self._verify_binding(conn)

    def ingest_webhook(
        self, *, event: str, delivery_id: str, signature: str, raw_body: bytes, secret: bytes, received_at: int | None = None,
    ) -> WebhookReceiptResult:
        envelope = (
            type(secret) is bytes and len(secret) >= MIN_SECRET_BYTES
            and type(raw_body) is bytes and 1 <= len(raw_body) <= MAX_PAYLOAD_BYTES
            and type(event) is str and event == "pull_request"
            and type(delivery_id) is str and bool(_UUID_RE.fullmatch(delivery_id))
            and type(signature) is str and bool(_SIG_RE.fullmatch(signature))
            and (received_at is None or (type(received_at) is int and 1 <= received_at <= MAX_SQLITE_INT))
        )
        if not admit(envelope, True, True, True, True):
            raise ValidationError("invalid envelope")
        ts = int(time.time()) if received_at is None else received_at
        expected_sig = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
        signed = hmac.compare_digest(signature, expected_sig)
        if not admit(envelope, signed, True, True, True):
            raise ValidationError("signature verification failed")

        document = registered = consistent = False
        try:
            p = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_json_constant, object_pairs_hook=_no_duplicate_keys)
            if not isinstance(p, dict):
                raise ValidationError
            action = p.get("action")
            inst, repo, pr = p.get("installation"), p.get("repository"), p.get("pull_request")
            if type(action) is not str or action not in ALLOWED_PR_ACTIONS or not all(isinstance(x, dict) for x in (inst, repo, pr)):
                raise ValidationError
            base, head = pr.get("base"), pr.get("head")
            if not (isinstance(base, dict) and isinstance(head, dict)) or not isinstance(base_repo := base.get("repo"), dict):
                raise ValidationError
            ids = (
                _require_pos_int(inst.get("id"), "installation.id"),
                _require_pos_int(repo.get("id"), "repository.id"),
                _require_full_name(repo.get("full_name")),
                _require_pos_int(base_repo.get("id"), "base.repo.id"),
                _require_full_name(base_repo.get("full_name")),
            )
            pr_num = _require_pos_int(p.get("number"), "number")
            nested_pr = _require_pos_int(pr.get("number"), "pull_request.number")
            base_sha = _require_hex40(base.get("sha"), "base.sha")
            head_sha = _require_hex40(head.get("sha"), "head.sha")
            document = True
            b = self._binding
            registered = ids == (b.installation_id, b.repository_id, b.full_name, b.repository_id, b.full_name)
            consistent = nested_pr == pr_num
        except (ValidationError, UnicodeDecodeError, ValueError, RecursionError):
            pass

        if not admit(envelope, signed, document, registered, consistent):
            if document and consistent and not registered:
                raise BindingMismatchError("webhook binding mismatch")
            raise ValidationError("pull request number mismatch" if document and not consistent else "invalid payload")

        payload_digest = hashlib.sha256(raw_body).hexdigest()
        with self._write_tx() as conn:
            self._verify_binding(conn)
            row = conn.execute(
                "SELECT pr_number, base_sha, head_sha, action, first_seen_at, payload_digest, conflicted "
                "FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            decision = decide_receipt(row is not None, bool(row[6]) if row else False, row[5] == payload_digest if row else False)
            if decision == RECEIPT_ACCEPT_NEW:
                rec = (pr_num, base_sha, head_sha, action, ts, payload_digest, False)
                conn.execute(
                    "INSERT INTO deliveries (delivery_id, pr_number, base_sha, head_sha, "
                    "action, first_seen_at, payload_digest, conflicted) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                    (delivery_id, *rec[:6]),
                )
            else:
                if decision != RECEIPT_DUPLICATE_NOOP:
                    conn.execute("UPDATE deliveries SET conflicted = 1 WHERE delivery_id = ?", (delivery_id,))
                rec = (*row[:6], decision != RECEIPT_DUPLICATE_NOOP or bool(row[6]))

        r_pr, r_base, r_head, r_act, r_ts, r_dig, r_conf = rec
        central_key, target_key = compute_pair_keys(self._binding.full_name, r_base, r_head)
        return WebhookReceiptResult(
            decision=decision, delivery_id=delivery_id, pr_number=r_pr, base_sha=r_base, head_sha=r_head,
            action=r_act, first_seen_at=r_ts, payload_digest=r_dig, conflicted=r_conf,
            central_key=central_key, target_key=target_key,
        )

    def record_poll(
        self, *, binding: RepositoryBinding, pr_number: int, snapshot_generation: int, disposition: str,
        base_sha: str | None, head_sha: str | None, central_seen: bool | None, target_seen: bool | None,
        observed_at: int | None = None,
    ) -> PollRecordResult:
        if not isinstance(binding, RepositoryBinding) or binding != self._binding:
            raise BindingMismatchError("poll binding mismatch")
        pr_num = _require_pos_int(pr_number, "pr_number")
        gen = _require_pos_int(snapshot_generation, "snapshot_generation")
        if type(disposition) is not str or disposition not in POLL_DISPOSITIONS:
            raise ValidationError("invalid disposition")
        if central_seen is not None:
            _require_bool(central_seen, "central_seen")
        if target_seen is not None:
            _require_bool(target_seen, "target_seen")
        if base_sha is not None:
            base_sha = _require_hex40(base_sha, "base_sha")
        if head_sha is not None:
            head_sha = _require_hex40(head_sha, "head_sha")
        c_seen, t_seen = central_seen is True, target_seen is True
        action = consume(
            base_sha is not None and head_sha is not None,
            base_sha is None and head_sha is None,
            disposition == "eligible", c_seen, t_seen,
        )
        if action == "reject":
            raise ValidationError("invalid poll consumption state")
        ts = int(time.time()) if observed_at is None else _require_pos_int(observed_at, "observed_at")
        c_db, t_db = (None if f is None else int(f) for f in (central_seen, target_seen))

        with self._write_tx() as conn:
            self._verify_binding(conn)
            if action == "write" and base_sha is not None and head_sha is not None:
                c_key, t_key = compute_pair_keys(self._binding.full_name, base_sha, head_sha)
                conn.execute(
                    "INSERT INTO consumed_pairs (base_sha, head_sha, central_key, target_key, "
                    "first_consumed_at, seen_central, seen_target) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(base_sha, head_sha) DO UPDATE SET "
                    "seen_central = MAX(seen_central, excluded.seen_central), "
                    "seen_target = MAX(seen_target, excluded.seen_target)",
                    (base_sha, head_sha, c_key, t_key, ts, int(c_seen), int(t_seen)),
                )
            row = conn.execute(
                "SELECT snapshot_generation, disposition, base_sha, head_sha, "
                "central_seen, target_seen, conflicted FROM latest_polls WHERE pr_number = ?",
                (pr_num,),
            ).fetchone()
            if row is None or gen > row[0]:
                conn.execute(
                    "INSERT OR REPLACE INTO latest_polls (pr_number, snapshot_generation, observed_at, "
                    "disposition, base_sha, head_sha, central_seen, target_seen, conflicted) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (pr_num, gen, ts, disposition, base_sha, head_sha, c_db, t_db),
                )
                outcome, r_gen, r_disp, r_base, r_head, r_conf = "updated", gen, disposition, base_sha, head_sha, False
            else:
                r_gen, r_disp, r_base, r_head = row[:4]
                if gen < r_gen:
                    outcome, r_conf = "ignored_stale", bool(row[6])
                elif not row[6] and row[1:6] == (disposition, base_sha, head_sha, c_db, t_db):
                    outcome, r_conf = "duplicate_noop", False
                else:
                    if not row[6]:
                        conn.execute("UPDATE latest_polls SET conflicted = 1 WHERE pr_number = ?", (pr_num,))
                    outcome, r_conf = "quarantined", True
            is_suppressed, _, _ = self._consumed_state(conn, r_base, r_head)

        return PollRecordResult(
            outcome=outcome, pr_number=pr_num, snapshot_generation=r_gen, disposition=r_disp,
            base_sha=r_base, head_sha=r_head, conflicted=r_conf, suppressed=is_suppressed,
        )

    def get_latest_poll(self, pr_number: int) -> PollSnapshot | None:
        pr_num = _require_pos_int(pr_number, "pr_number")
        with self._read_tx() as conn:
            self._verify_binding(conn)
            row = conn.execute(
                "SELECT snapshot_generation, observed_at, disposition, base_sha, head_sha, "
                "central_seen, target_seen, conflicted FROM latest_polls WHERE pr_number = ?",
                (pr_num,),
            ).fetchone()
            if row is None:
                return None
            return PollSnapshot(
                pr_number=pr_num,
                snapshot_generation=row[0],
                observed_at=row[1],
                disposition=row[2],
                base_sha=row[3],
                head_sha=row[4],
                central_seen=None if row[5] is None else bool(row[5]),
                target_seen=None if row[6] is None else bool(row[6]),
                conflicted=bool(row[7]),
            )

    def _consumed_state(
        self, conn: sqlite3.Connection, base_sha: str | None, head_sha: str | None
    ) -> tuple[bool, bool, bool]:
        c_row = (
            conn.execute(
                "SELECT seen_central, seen_target FROM consumed_pairs WHERE base_sha = ? AND head_sha = ?",
                (base_sha, head_sha),
            ).fetchone()
            if base_sha is not None and head_sha is not None
            else None
        )
        prior = c_row is not None
        seen_c, seen_t = (bool(c_row[0]), bool(c_row[1])) if prior else (False, False)
        return suppressed(prior, seen_c, seen_t), seen_c, seen_t

    def _build_observation(
        self, conn: sqlite3.Connection, pr_number: int, base_sha: str, head_sha: str
    ) -> PairObservation | None:
        d_rows = conn.execute(
            "SELECT delivery_id, first_seen_at, conflicted FROM deliveries "
            "WHERE pr_number = ? AND base_sha = ? AND head_sha = ? ORDER BY delivery_id",
            (pr_number, base_sha, head_sha),
        ).fetchall()
        p_row = conn.execute(
            "SELECT snapshot_generation, observed_at, disposition, base_sha, head_sha, "
            "central_seen, target_seen, conflicted FROM latest_polls WHERE pr_number = ?",
            (pr_number,),
        ).fetchone()
        if not d_rows and (p_row is None or p_row[3:5] != (base_sha, head_sha)):
            return None

        delivery_ids = tuple(r[0] for r in d_rows)
        has_conflicted_receipt = any(bool(r[2]) for r in d_rows)
        poll_gen, poll_obs, poll_disp, poll_base, poll_head, raw_c, raw_t, raw_conf = p_row or (None,) * 7 + (0,)
        poll_conf = bool(raw_conf)
        is_suppressed, seen_central, seen_target = self._consumed_state(conn, base_sha, head_sha)

        if has_conflicted_receipt or poll_conf:
            status = "quarantined"
        elif is_suppressed:
            status = "suppressed"
        elif p_row is None:
            status = "pending"
        elif poll_disp == "incomplete":
            status = "incomplete"
        elif poll_base is not None and (poll_base, poll_head) != (base_sha, head_sha):
            status = "stale"
        elif poll_disp in ("closed", "draft", "excluded"):
            status = poll_disp
        elif raw_c != 0 or raw_t != 0:
            status = "incomplete"
        else:
            status = "observed_match"

        central_key, target_key = compute_pair_keys(self._binding.full_name, base_sha, head_sha)
        return PairObservation(
            pr_number=pr_number, base_sha=base_sha, head_sha=head_sha,
            central_key=central_key, target_key=target_key, status=status,
            delivery_ids=delivery_ids, receipt_count=len(delivery_ids),
            first_receipt_at=min((r[1] for r in d_rows), default=None),
            has_conflicted_receipt=has_conflicted_receipt, poll_generation=poll_gen,
            poll_disposition=poll_disp, poll_observed_at=poll_obs, poll_conflicted=poll_conf,
            suppressed=is_suppressed, seen_central=seen_central, seen_target=seen_target,
            observation_only=True,
        )

    def get_observation(self, pr_number: int, base_sha: str, head_sha: str) -> PairObservation | None:
        pr_num = _require_pos_int(pr_number, "pr_number")
        base = _require_hex40(base_sha, "base_sha")
        head = _require_hex40(head_sha, "head_sha")
        with self._read_tx() as conn:
            self._verify_binding(conn)
            return self._build_observation(conn, pr_num, base, head)

    def list_observations(
        self, pr_number: int | None = None
    ) -> tuple[PairObservation, ...]:
        pr_filter = None if pr_number is None else _require_pos_int(pr_number, "pr_number")
        with self._read_tx() as conn:
            self._verify_binding(conn)
            if pr_filter is None:
                keys = conn.execute(
                    "SELECT pr_number, base_sha, head_sha FROM deliveries "
                    "UNION "
                    "SELECT pr_number, base_sha, head_sha FROM latest_polls "
                    "WHERE base_sha IS NOT NULL AND head_sha IS NOT NULL "
                    "ORDER BY 1, 2, 3"
                ).fetchall()
            else:
                keys = conn.execute(
                    "SELECT pr_number, base_sha, head_sha FROM deliveries WHERE pr_number = ? "
                    "UNION "
                    "SELECT pr_number, base_sha, head_sha FROM latest_polls "
                    "WHERE pr_number = ? AND base_sha IS NOT NULL AND head_sha IS NOT NULL "
                    "ORDER BY 1, 2, 3",
                    (pr_filter, pr_filter),
                ).fetchall()
            out: list[PairObservation] = []
            for pr_n, base_s, head_s in keys:
                obs = self._build_observation(conn, pr_n, base_s, head_s)
                if obs is not None:
                    out.append(obs)
            return tuple(out)
