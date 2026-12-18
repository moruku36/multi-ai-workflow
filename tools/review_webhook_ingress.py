"""Observation-only GitHub pull_request webhook ingress and poll reconciliation.

Operational contract and limits:
- One immutable RepositoryBinding per SQLite database file.
- Callers must ensure a trusted, preprovisioned private directory on
  Linux/macOS, hard links, and database continuity; owner, permissions, and
  symlink targets are not checked.
- The constructor initializes an absent file via a private same-directory
  temporary database and an atomic no-overwrite hard link, so new instances
  cannot distinguish database loss from first use.
- Later operations on the same instance do not create a missing database.
- Validation checks the four required table names and a single matching
  binding row; missing tables or binding are refused without repair, and
  full schema, row, or history integrity checks are not performed.
- No network I/O, HTTP server, credential reading, logging, review execution,
  queueing, leasing, approval, or reservation writing.
- Every queried observation (including observed_match) is historical observation
  only, never authorization; observed_match may come solely from poll
  reconciliation and is not post-delivery confirmation.
- Poll reconciliation is a narrow trusted input contract: the caller is
  responsible for complete inventory, non-fork/public/default checks, creation
  and update cutoffs, current base/head tips, registration, and ledger/target
  reads. Webhooks never shortcut poll eligibility.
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
    if type(value) is not str or len(value) > 200 or not _FULL_NAME_RE.fullmatch(value):
        raise ValidationError("invalid full_name")
    owner, repo = value.split("/", 1)
    if owner in (".", "..") or repo in (".", ".."):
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


def decide_receipt(existing: bool, conflict: bool, same_digest: bool) -> str:
    """Pure receipt dedup decision mirrored in Receipt.lean."""
    if (
        type(existing) is not bool
        or type(conflict) is not bool
        or type(same_digest) is not bool
    ):
        raise ValidationError("receipt decision inputs must be bool")
    if conflict:
        return RECEIPT_QUARANTINE
    if not existing:
        return RECEIPT_ACCEPT_NEW
    if same_digest:
        return RECEIPT_DUPLICATE_NOOP
    return RECEIPT_QUARANTINE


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
        self,
        *,
        event: str,
        delivery_id: str,
        signature: str,
        raw_body: bytes,
        secret: bytes,
        received_at: int | None = None,
    ) -> WebhookReceiptResult:
        if type(secret) is not bytes or len(secret) < MIN_SECRET_BYTES:
            raise ValidationError("invalid secret")
        if type(raw_body) is not bytes or not (1 <= len(raw_body) <= MAX_PAYLOAD_BYTES):
            raise ValidationError("invalid payload size")
        if type(event) is not str or event != "pull_request":
            raise ValidationError("unsupported event")
        if type(delivery_id) is not str or not _UUID_RE.fullmatch(delivery_id):
            raise ValidationError("invalid delivery_id")
        if type(signature) is not str or not _SIG_RE.fullmatch(signature):
            raise ValidationError("invalid signature")
        ts = int(time.time()) if received_at is None else _require_pos_int(received_at, "received_at")

        expected_sig = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            raise ValidationError("signature verification failed")

        try:
            payload = json.loads(
                raw_body.decode("utf-8"),
                parse_constant=_reject_json_constant,
                object_pairs_hook=_no_duplicate_keys,
            )
        except ValidationError:
            raise
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ValidationError("invalid json payload") from None

        if not isinstance(payload, dict):
            raise ValidationError("payload must be object")

        action = payload.get("action")
        if type(action) is not str or action not in ALLOWED_PR_ACTIONS:
            raise ValidationError("unsupported action")

        installation = payload.get("installation")
        repo = payload.get("repository")
        pr = payload.get("pull_request")
        if not (isinstance(installation, dict) and isinstance(repo, dict) and isinstance(pr, dict)):
            raise ValidationError("missing required objects")

        inst_id = _require_pos_int(installation.get("id"), "installation.id")
        repo_id = _require_pos_int(repo.get("id"), "repository.id")
        repo_name = _require_full_name(repo.get("full_name"))
        pr_num = _require_pos_int(payload.get("number"), "number")
        if _require_pos_int(pr.get("number"), "pull_request.number") != pr_num:
            raise ValidationError("pull request number mismatch")

        base = pr.get("base")
        head = pr.get("head")
        if not (isinstance(base, dict) and isinstance(head, dict)):
            raise ValidationError("missing base or head")
        base_repo = base.get("repo")
        if not isinstance(base_repo, dict):
            raise ValidationError("missing base.repo")
        base_repo_id = _require_pos_int(base_repo.get("id"), "base.repo.id")
        base_repo_name = _require_full_name(base_repo.get("full_name"))
        base_sha = _require_hex40(base.get("sha"), "base.sha")
        head_sha = _require_hex40(head.get("sha"), "head.sha")

        b = self._binding
        if (
            inst_id != b.installation_id
            or repo_id != b.repository_id
            or repo_name != b.full_name
            or base_repo_id != b.repository_id
            or base_repo_name != b.full_name
        ):
            raise BindingMismatchError("webhook binding mismatch")

        payload_digest = hashlib.sha256(raw_body).hexdigest()

        with self._write_tx() as conn:
            self._verify_binding(conn)
            row = conn.execute(
                "SELECT first_seen_at, payload_digest, pr_number, base_sha, head_sha, action, conflicted "
                "FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                decision = decide_receipt(False, False, False)
                conn.execute(
                    "INSERT INTO deliveries (delivery_id, first_seen_at, payload_digest, pr_number, "
                    "base_sha, head_sha, action, conflicted) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                    (delivery_id, ts, payload_digest, pr_num, base_sha, head_sha, action),
                )
                r_ts, r_dig, r_pr, r_base, r_head, r_act, r_conf = (
                    ts,
                    payload_digest,
                    pr_num,
                    base_sha,
                    head_sha,
                    action,
                    False,
                )
            else:
                r_ts, r_dig, r_pr, r_base, r_head, r_act, r_conf_i = row
                r_conf = bool(r_conf_i)
                same = hmac.compare_digest(r_dig, payload_digest)
                decision = decide_receipt(True, r_conf, same)
                if decision == RECEIPT_QUARANTINE and not r_conf:
                    conn.execute(
                        "UPDATE deliveries SET conflicted = 1 WHERE delivery_id = ?",
                        (delivery_id,),
                    )
                    r_conf = True

        central_key, target_key = compute_pair_keys(self._binding.full_name, r_base, r_head)
        return WebhookReceiptResult(
            decision=decision,
            delivery_id=delivery_id,
            pr_number=r_pr,
            base_sha=r_base,
            head_sha=r_head,
            action=r_act,
            first_seen_at=r_ts,
            payload_digest=r_dig,
            conflicted=r_conf,
            central_key=central_key,
            target_key=target_key,
        )

    def record_poll(
        self,
        *,
        binding: RepositoryBinding,
        pr_number: int,
        snapshot_generation: int,
        disposition: str,
        base_sha: str | None,
        head_sha: str | None,
        central_seen: bool | None,
        target_seen: bool | None,
        observed_at: int | None = None,
    ) -> PollRecordResult:
        if not isinstance(binding, RepositoryBinding) or binding != self._binding:
            raise BindingMismatchError("poll binding mismatch")
        pr_num = _require_pos_int(pr_number, "pr_number")
        gen = _require_pos_int(snapshot_generation, "snapshot_generation")
        if type(disposition) is not str or disposition not in POLL_DISPOSITIONS:
            raise ValidationError("invalid disposition")
        for name, flag in (("central_seen", central_seen), ("target_seen", target_seen)):
            if flag is not None and type(flag) is not bool:
                raise ValidationError(f"invalid {name}")
        if base_sha is None and head_sha is None:
            if disposition == "eligible":
                raise ValidationError("eligible poll requires base_sha and head_sha")
            if central_seen is True or target_seen is True:
                raise ValidationError("consumed poll requires base_sha and head_sha")
        else:
            base_sha = _require_hex40(base_sha, "base_sha")
            head_sha = _require_hex40(head_sha, "head_sha")
        ts = int(time.time()) if observed_at is None else _require_pos_int(observed_at, "observed_at")
        c_db = None if central_seen is None else int(central_seen)
        t_db = None if target_seen is None else int(target_seen)

        with self._write_tx() as conn:
            self._verify_binding(conn)
            if base_sha is not None and head_sha is not None and (
                central_seen is True or target_seen is True
            ):
                c_key, t_key = compute_pair_keys(self._binding.full_name, base_sha, head_sha)
                conn.execute(
                    "INSERT INTO consumed_pairs (base_sha, head_sha, central_key, target_key, "
                    "first_consumed_at, seen_central, seen_target) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(base_sha, head_sha) DO UPDATE SET "
                    "seen_central = MAX(seen_central, excluded.seen_central), "
                    "seen_target = MAX(seen_target, excluded.seen_target)",
                    (base_sha, head_sha, c_key, t_key, ts, int(central_seen is True), int(target_seen is True)),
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
                outcome, r_gen, r_disp, r_base, r_head, r_conf = (
                    "updated",
                    gen,
                    disposition,
                    base_sha,
                    head_sha,
                    False,
                )
            elif gen < row[0]:
                outcome, r_gen, r_disp, r_base, r_head, r_conf = (
                    "ignored_stale",
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    bool(row[6]),
                )
            else:
                same_data = (row[1], row[2], row[3], row[4], row[5]) == (
                    disposition,
                    base_sha,
                    head_sha,
                    c_db,
                    t_db,
                )
                if same_data and not row[6]:
                    outcome, r_conf = "duplicate_noop", False
                else:
                    if not row[6]:
                        conn.execute(
                            "UPDATE latest_polls SET conflicted = 1 WHERE pr_number = ?",
                            (pr_num,),
                        )
                    outcome, r_conf = "quarantined", True
                r_gen, r_disp, r_base, r_head = row[0], row[1], row[2], row[3]

            suppressed = False
            if r_base is not None and r_head is not None:
                suppressed = (
                    conn.execute(
                        "SELECT 1 FROM consumed_pairs WHERE base_sha = ? AND head_sha = ?",
                        (r_base, r_head),
                    ).fetchone()
                    is not None
                )

        return PollRecordResult(
            outcome=outcome,
            pr_number=pr_num,
            snapshot_generation=r_gen,
            disposition=r_disp,
            base_sha=r_base,
            head_sha=r_head,
            conflicted=r_conf,
            suppressed=suppressed,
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
        if not d_rows and (p_row is None or (p_row[3], p_row[4]) != (base_sha, head_sha)):
            return None
        c_row = conn.execute(
            "SELECT seen_central, seen_target FROM consumed_pairs WHERE base_sha = ? AND head_sha = ?",
            (base_sha, head_sha),
        ).fetchone()

        delivery_ids = tuple(r[0] for r in d_rows)
        first_receipt_at = min((r[1] for r in d_rows), default=None)
        has_conflicted_receipt = any(bool(r[2]) for r in d_rows)
        poll_gen = p_row[0] if p_row else None
        poll_obs = p_row[1] if p_row else None
        poll_disp = p_row[2] if p_row else None
        poll_base = p_row[3] if p_row else None
        poll_head = p_row[4] if p_row else None
        poll_c = None if (p_row is None or p_row[5] is None) else bool(p_row[5])
        poll_t = None if (p_row is None or p_row[6] is None) else bool(p_row[6])
        poll_conf = bool(p_row[7]) if p_row else False
        suppressed = c_row is not None
        seen_central = bool(c_row[0]) if c_row else False
        seen_target = bool(c_row[1]) if c_row else False

        if has_conflicted_receipt or poll_conf:
            status = "quarantined"
        elif suppressed:
            status = "suppressed"
        elif p_row is None:
            status = "pending"
        elif poll_disp == "incomplete":
            status = "incomplete"
        elif poll_base is not None and (poll_base != base_sha or poll_head != head_sha):
            status = "stale"
        elif poll_disp in ("closed", "draft", "excluded"):
            status = poll_disp
        elif poll_c is not False or poll_t is not False:
            status = "incomplete"
        else:
            status = "observed_match"

        central_key, target_key = compute_pair_keys(self._binding.full_name, base_sha, head_sha)
        return PairObservation(
            pr_number=pr_number,
            base_sha=base_sha,
            head_sha=head_sha,
            central_key=central_key,
            target_key=target_key,
            status=status,
            delivery_ids=delivery_ids,
            receipt_count=len(delivery_ids),
            first_receipt_at=first_receipt_at,
            has_conflicted_receipt=has_conflicted_receipt,
            poll_generation=poll_gen,
            poll_disposition=poll_disp,
            poll_observed_at=poll_obs,
            poll_conflicted=poll_conf,
            suppressed=suppressed,
            seen_central=seen_central,
            seen_target=seen_target,
            observation_only=True,
        )

    def get_observation(
        self, pr_number: int, base_sha: str, head_sha: str
    ) -> PairObservation | None:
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
