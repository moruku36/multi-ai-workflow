from collections.abc import Callable
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any
import unittest
import uuid

import review_webhook_ingress as rwi

FAKE_SECRET = b"fake-test-secret-0123456789abcdef"
BASE_A = "a" * 40
HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
BASE_B = "b" * 40
HEAD_3 = "3" * 40

RECEIPT_TRUTH_TABLE = [
    (False, False, False, "accept_new"),
    (False, False, True, "accept_new"),
    (False, True, False, "quarantine"),
    (False, True, True, "quarantine"),
    (True, False, False, "quarantine"),
    (True, False, True, "duplicate_noop"),
    (True, True, False, "quarantine"),
    (True, True, True, "quarantine"),
]


def _sign(raw: bytes, secret: bytes = FAKE_SECRET) -> str:
    return "sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest()


def _make_payload(
    binding: rwi.RepositoryBinding,
    *,
    pr_number: int = 7,
    action: str = "opened",
    base_sha: str = BASE_A,
    head_sha: str = HEAD_1,
    head_repo: dict | None = None,
    extra_pr: dict | None = None,
) -> bytes:
    pr_obj: dict = {
        "number": pr_number,
        "base": {
            "sha": base_sha,
            "repo": {"id": binding.repository_id, "full_name": binding.full_name},
        },
        "head": {"sha": head_sha, "repo": head_repo},
    }
    if extra_pr:
        pr_obj.update(extra_pr)
    doc = {
        "action": action,
        "number": pr_number,
        "installation": {"id": binding.installation_id},
        "repository": {"id": binding.repository_id, "full_name": binding.full_name},
        "pull_request": pr_obj,
    }
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


class ReviewWebhookIngressTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ingress.sqlite3"
        self.binding = rwi.RepositoryBinding(42, 9001, "Acme-Org/Multi-AI-Workflow")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _delivery_count(self) -> int:
        conn = sqlite3.connect(str(self.db_path))
        try:
            return conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]
        finally:
            conn.close()

    def _ingest(
        self,
        store: rwi.ReviewWebhookIngress,
        raw: bytes,
        *,
        did: str | None = None,
        received_at: int = 100,
        sig: str | None = None,
    ) -> rwi.WebhookReceiptResult:
        return store.ingest_webhook(
            event="pull_request",
            delivery_id=str(uuid.uuid4()) if did is None else did,
            signature=_sign(raw) if sig is None else sig,
            raw_body=raw,
            secret=FAKE_SECRET,
            received_at=received_at,
        )

    def _poll(
        self,
        store: rwi.ReviewWebhookIngress,
        pr_number: int,
        gen: int,
        disposition: str = "eligible",
        *,
        binding: rwi.RepositoryBinding | None = None,
        base_sha: str | None = BASE_A,
        head_sha: str | None = HEAD_1,
        central_seen: Any = False,
        target_seen: Any = False,
        observed_at: int = 100,
    ) -> rwi.PollRecordResult:
        return store.record_poll(
            binding=self.binding if binding is None else binding,
            pr_number=pr_number,
            snapshot_generation=gen,
            disposition=disposition,
            base_sha=base_sha,
            head_sha=head_sha,
            central_seen=central_seen,
            target_seen=target_seen,
            observed_at=observed_at,
        )

    def _run_synchronized(
        self,
        workers: list[Callable[[threading.Barrier], Any]],
        timeout: float = 10.0,
    ) -> list[Any]:
        barrier = threading.Barrier(len(workers), timeout=timeout)
        results: list[Any] = [None] * len(workers)
        errors: list[BaseException] = []
        err_lock = threading.Lock()

        def _runner(idx: int, fn: Callable[[threading.Barrier], Any]) -> None:
            try:
                results[idx] = fn(barrier)
            except BaseException as exc:
                barrier.abort()
                with err_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=_runner, args=(i, fn), daemon=True)
            for i, fn in enumerate(workers)
        ]
        for t in threads:
            t.start()
        deadline = time.monotonic() + timeout
        for t in threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        alive = [t for t in threads if t.is_alive()]
        if alive:
            barrier.abort()
            for t in alive:
                t.join(timeout=1.0)
        self.assertEqual([t for t in threads if t.is_alive()], [])
        self.assertEqual(errors, [])
        return results

    def test_receipt_decision_truth_table(self) -> None:
        observed = [
            (e, c, s, rwi.decide_receipt(e, c, s))
            for e, c, s, _ in RECEIPT_TRUTH_TABLE
        ]
        self.assertEqual(observed, RECEIPT_TRUTH_TABLE)
        with self.assertRaises(rwi.ValidationError):
            rwi.decide_receipt(1, False, False)  # type: ignore[arg-type]

    def test_keys_compatibility_with_public_contract(self) -> None:
        repo = self.binding.full_name
        expected_digest = hashlib.sha256(
            (repo.lower() + "\0" + BASE_A + "\0" + HEAD_1).encode()
        ).hexdigest()
        expected_central = "central-v1:" + expected_digest
        expected_target = BASE_A + ":" + HEAD_1
        self.assertEqual(
            rwi.compute_pair_keys(repo, BASE_A, HEAD_1),
            (expected_central, expected_target),
        )
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        res = self._ingest(store, _make_payload(self.binding))
        self.assertEqual((res.central_key, res.target_key), (expected_central, expected_target))

    def test_happy_path_fork_head_and_restart(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        did = str(uuid.uuid4())
        raw = _make_payload(
            self.binding,
            head_repo={"id": 77777, "full_name": "external-fork/Multi-AI-Workflow"},
        )
        res = self._ingest(store, raw, did=did, received_at=1000)
        self.assertEqual(res.decision, rwi.RECEIPT_ACCEPT_NEW)
        obs = store.get_observation(7, BASE_A, HEAD_1)
        assert obs is not None
        self.assertEqual(obs.status, "pending")
        self.assertEqual(obs.delivery_ids, (did,))
        self.assertTrue(obs.observation_only)

        poll = self._poll(store, 7, 1, observed_at=1010)
        self.assertEqual(poll.outcome, "updated")

        reopened = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        obs2 = reopened.get_observation(7, BASE_A, HEAD_1)
        assert obs2 is not None
        self.assertEqual(obs2.status, "observed_match")
        self.assertEqual(obs2.poll_generation, 1)
        self.assertEqual(obs2.delivery_ids, (did,))
        self.assertTrue(obs2.observation_only)

    def test_validation_bounds_tamper_and_zero_writes(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        valid_raw = _make_payload(self.binding)
        valid_id = "01234567-89ab-4def-89ab-0123456789ab"
        bad_cases: list[tuple[type[Exception], dict]] = [
            (rwi.ValidationError, {"raw_body": b"", "signature": _sign(b"")}),
            (
                rwi.ValidationError,
                {
                    "raw_body": b"x" * (rwi.MAX_PAYLOAD_BYTES + 1),
                    "signature": "sha256=" + ("0" * 64),
                },
            ),
            (rwi.ValidationError, {"secret": b"short"}),
            (rwi.ValidationError, {"event": "push"}),
            (rwi.ValidationError, {"delivery_id": valid_id.upper()}),
            (rwi.ValidationError, {"signature": _sign(valid_raw).upper()}),
            (rwi.ValidationError, {"signature": "sha256=" + ("0" * 64)}),
            (rwi.ValidationError, {"raw_body": valid_raw + b" ", "signature": _sign(valid_raw)}),
        ]
        for exc_type, overrides in bad_cases:
            kwargs = {
                "event": "pull_request",
                "delivery_id": valid_id,
                "signature": _sign(valid_raw),
                "raw_body": valid_raw,
                "secret": FAKE_SECRET,
                "received_at": 100,
            }
            kwargs.update(overrides)
            with self.assertRaises(exc_type) as ctx:
                store.ingest_webhook(**kwargs)
            self.assertNotIn(FAKE_SECRET.decode(), str(ctx.exception))

        malformed_bodies = [
            b"\xff\xfe",
            b"{not-json",
            b'{"a":1,"a":2}',
            b'{"number":NaN}',
            b"[]",
            _make_payload(self.binding, action="edited"),
            _make_payload(self.binding, base_sha=BASE_A.upper()),
            _make_payload(self.binding, head_sha=HEAD_1 + "\n"),
            json.dumps(
                {
                    **json.loads(valid_raw),
                    "number": True,
                }
            ).encode(),
            json.dumps(
                {
                    **json.loads(valid_raw),
                    "number": 99,
                }
            ).encode(),
        ]
        for body in malformed_bodies:
            with self.assertRaises(rwi.ValidationError):
                self._ingest(store, body)

        wrong_bindings = [
            rwi.RepositoryBinding(43, 9001, self.binding.full_name),
            rwi.RepositoryBinding(42, 9002, self.binding.full_name),
            rwi.RepositoryBinding(42, 9001, self.binding.full_name.lower()),
        ]
        for wb in wrong_bindings:
            with self.assertRaises(rwi.BindingMismatchError):
                self._ingest(store, _make_payload(wb))
        self.assertEqual(self._delivery_count(), 0)

    def test_immutable_binding_on_reopen_and_poll(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        for bad in (
            rwi.RepositoryBinding(43, 9001, self.binding.full_name),
            rwi.RepositoryBinding(42, 9002, self.binding.full_name),
            rwi.RepositoryBinding(42, 9001, "Acme-Org/Renamed-Repo"),
        ):
            with self.assertRaises(rwi.BindingMismatchError):
                rwi.ReviewWebhookIngress(self.db_path, bad)
            with self.assertRaises(rwi.BindingMismatchError):
                self._poll(store, 7, 1, "closed", binding=bad, base_sha=None, head_sha=None)

    def test_replay_and_persistent_conflict_quarantine(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        did = str(uuid.uuid4())
        raw1 = _make_payload(self.binding, action="opened", head_sha=HEAD_1)
        raw2 = _make_payload(self.binding, action="synchronize", head_sha=HEAD_2)

        r1 = self._ingest(store, raw1, did=did, received_at=200)
        self.assertEqual(r1.decision, "accept_new")

        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        r_dup = self._ingest(store, raw1, did=did, received_at=300)
        self.assertEqual(r_dup.decision, "duplicate_noop")
        self.assertEqual(r_dup.first_seen_at, 200)

        r_conf = self._ingest(store, raw2, did=did, received_at=400)
        self.assertEqual(r_conf.decision, "quarantine")
        self.assertTrue(r_conf.conflicted)

        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        r_replay = self._ingest(store, raw1, did=did, received_at=500)
        self.assertEqual(r_replay.decision, "quarantine")
        self.assertEqual(r_replay.first_seen_at, 200)

        self._poll(store, 7, 1, observed_at=510)
        obs = store.get_observation(7, BASE_A, HEAD_1)
        assert obs is not None
        self.assertEqual(obs.status, "quarantined")
        self.assertIsNone(store.get_observation(7, BASE_A, HEAD_2))

    def test_privacy_no_secret_signature_or_payload_text_stored(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        raw = _make_payload(
            self.binding,
            extra_pr={
                "title": "SENSITIVE_PR_TITLE_999",
                "body": "PRIVATE_BODY_MARKER_888",
                "user": {"login": "secret-actor-login"},
            },
        )
        sig = _sign(raw)
        self._ingest(store, raw, sig=sig)
        db_bytes = self.db_path.read_bytes()
        for forbidden in (
            FAKE_SECRET,
            sig.encode(),
            b"SENSITIVE_PR_TITLE_999",
            b"PRIVATE_BODY_MARKER_888",
            b"secret-actor-login",
        ):
            self.assertNotIn(forbidden, db_bytes)

    def test_poll_dispositions_ordering_ties_and_stale_receipts(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        d1 = str(uuid.uuid4())
        raw1 = _make_payload(self.binding, pr_number=11, action="opened", head_sha=HEAD_1)
        self._ingest(store, raw1, did=d1)

        for gen, disp in ((1, "draft"), (2, "closed"), (3, "excluded"), (4, "incomplete")):
            self._poll(store, 11, gen, disp, observed_at=100 + gen)
            obs = store.get_observation(11, BASE_A, HEAD_1)
            assert obs is not None
            self.assertEqual(obs.status, disp)

        # Unknown reservation flag -> incomplete (no progress); non-bool rejected.
        with self.assertRaises(rwi.ValidationError):
            self._poll(store, 11, 5, central_seen=0, observed_at=105)
        self._poll(store, 11, 5, central_seen=None, observed_at=105)
        self.assertEqual(store.get_observation(11, BASE_A, HEAD_1).status, "incomplete")  # type: ignore[union-attr]

        # Webhook ready_for_review does not shortcut draft poll.
        self._poll(store, 11, 6, "draft", observed_at=106)
        raw_ready = _make_payload(self.binding, pr_number=11, action="ready_for_review", head_sha=HEAD_1)
        self._ingest(store, raw_ready, received_at=107)
        self.assertEqual(store.get_observation(11, BASE_A, HEAD_1).status, "draft")  # type: ignore[union-attr]

        # Newer poll moves PR to HEAD_2 (poll-only) and marks old receipt stale; old gen ignored.
        self._poll(store, 11, 8, head_sha=HEAD_2, observed_at=108)
        stale_poll = self._poll(store, 11, 7, "closed", head_sha=HEAD_1, observed_at=109)
        self.assertEqual(stale_poll.outcome, "ignored_stale")
        old_obs = store.get_observation(11, BASE_A, HEAD_1)
        new_obs = store.get_observation(11, BASE_A, HEAD_2)
        assert old_obs is not None and new_obs is not None
        self.assertEqual(old_obs.status, "stale")
        self.assertEqual(old_obs.receipt_count, 2)
        self.assertEqual(new_obs.status, "observed_match")
        self.assertEqual(new_obs.receipt_count, 0)

        # Exact tie is noop; contradictory tie fails closed until newer generation.
        tie_ok = self._poll(store, 11, 8, head_sha=HEAD_2, observed_at=110)
        self.assertEqual(tie_ok.outcome, "duplicate_noop")
        tie_bad = self._poll(store, 11, 8, "draft", head_sha=HEAD_2, observed_at=111)
        self.assertEqual(tie_bad.outcome, "quarantined")
        self.assertEqual(store.get_observation(11, BASE_A, HEAD_2).status, "quarantined")  # type: ignore[union-attr]
        self._poll(store, 11, 9, head_sha=HEAD_2, observed_at=112)
        self.assertEqual(store.get_observation(11, BASE_A, HEAD_2).status, "observed_match")  # type: ignore[union-attr]

    def test_central_and_target_suppression_sticky_across_prs_and_restart(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        d_pr1, d_pr2 = str(uuid.uuid4()), str(uuid.uuid4())
        for pr, did in ((1, d_pr1), (2, d_pr2)):
            raw = _make_payload(self.binding, pr_number=pr, base_sha=BASE_A, head_sha=HEAD_1)
            self._ingest(store, raw, did=did)
            self._poll(store, pr, 1, observed_at=101)
        self.assertEqual(store.get_observation(1, BASE_A, HEAD_1).delivery_ids, (d_pr1,))  # type: ignore[union-attr]
        self.assertEqual(store.get_observation(2, BASE_A, HEAD_1).delivery_ids, (d_pr2,))  # type: ignore[union-attr]

        # Central seen on PR 1 suppresses both PR 1 and PR 2 durably after restart.
        self._poll(store, 1, 2, central_seen=True, observed_at=102)
        reopened = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        self._poll(reopened, 2, 2, observed_at=103)
        o1 = reopened.get_observation(1, BASE_A, HEAD_1)
        o2 = reopened.get_observation(2, BASE_A, HEAD_1)
        assert o1 is not None and o2 is not None
        self.assertEqual((o1.status, o2.status), ("suppressed", "suppressed"))
        self.assertTrue(o2.seen_central)

        # Target seen on PR 3 suppresses PR 4 for same pair.
        self._poll(reopened, 3, 1, base_sha=BASE_B, head_sha=HEAD_3, target_seen=True, observed_at=104)
        self._poll(reopened, 4, 1, base_sha=BASE_B, head_sha=HEAD_3, observed_at=105)
        o4 = reopened.get_observation(4, BASE_B, HEAD_3)
        assert o4 is not None
        self.assertEqual(o4.status, "suppressed")
        self.assertTrue(o4.seen_target)

    def test_concurrent_independent_connections_share_one_observation(self) -> None:
        rwi.ReviewWebhookIngress(self.db_path, self.binding)
        delivery_ids = [str(uuid.uuid4()) for _ in range(4)]

        def _make_wh(did: str, idx: int) -> Callable[[threading.Barrier], None]:
            def _worker(barrier: threading.Barrier) -> None:
                client = rwi.ReviewWebhookIngress(self.db_path, self.binding)
                raw = _make_payload(self.binding, pr_number=55, action="synchronize")
                barrier.wait()
                res = self._ingest(client, raw, did=did, received_at=200 + idx)
                self.assertEqual(res.decision, "accept_new")

            return _worker

        def _poll_worker(barrier: threading.Barrier) -> None:
            client = rwi.ReviewWebhookIngress(self.db_path, self.binding)
            barrier.wait()
            res = self._poll(client, 55, 1, observed_at=250)
            self.assertEqual(res.outcome, "updated")

        self._run_synchronized(
            [_make_wh(did, i) for i, did in enumerate(delivery_ids)] + [_poll_worker]
        )

        reader = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        all_obs = reader.list_observations(pr_number=55)
        self.assertEqual(len(all_obs), 1)
        obs = all_obs[0]
        self.assertEqual(obs.status, "observed_match")
        self.assertEqual(obs.receipt_count, len(delivery_ids))
        self.assertEqual(obs.delivery_ids, tuple(sorted(delivery_ids)))



    def test_persistence_failure_and_bounded_lock_timeout(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding, lock_timeout=0.05)
        raw = _make_payload(self.binding)
        blocker = sqlite3.connect(str(self.db_path), isolation_level=None)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(rwi.PersistenceError):
                self._ingest(store, raw)
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

        self.db_path.write_bytes(b"corrupted-not-sqlite")
        with self.assertRaises(rwi.PersistenceError) as ctx:
            self._ingest(store, raw)
        self.assertNotIn(FAKE_SECRET.decode(), str(ctx.exception))

    def test_existing_empty_partial_unbound_and_deleted_db_fail_closed(self) -> None:
        empty_path = Path(self._tmp.name) / "empty.sqlite3"
        empty_path.write_bytes(b"")
        with self.assertRaises(rwi.PersistenceError):
            rwi.ReviewWebhookIngress(empty_path, self.binding)
        self.assertEqual(empty_path.read_bytes(), b"")

        empty_sql = Path(self._tmp.name) / "empty_sql.sqlite3"
        conn = sqlite3.connect(str(empty_sql))
        try:
            conn.execute("CREATE TABLE tmp_t (x INTEGER)")
            conn.execute("DROP TABLE tmp_t")
            conn.commit()
        finally:
            conn.close()
        empty_sql_bytes = empty_sql.read_bytes()
        self.assertGreater(len(empty_sql_bytes), 0)
        with self.assertRaises(rwi.PersistenceError):
            rwi.ReviewWebhookIngress(empty_sql, self.binding)
        self.assertEqual(empty_sql.read_bytes(), empty_sql_bytes)

        def _seed(path: Path) -> rwi.ReviewWebhookIngress:
            s = rwi.ReviewWebhookIngress(path, self.binding)
            self._ingest(s, _make_payload(self.binding))
            self._poll(s, 7, 1, central_seen=True)
            return s

        other = rwi.RepositoryBinding(43, 9002, "Other-Org/Other-Repo")
        all_tables = ("binding", "deliveries", "latest_polls", "consumed_pairs")
        corruptions = [
            ("binding", "DROP TABLE binding"),
            ("deliveries", "DROP TABLE deliveries"),
            ("latest_polls", "DROP TABLE latest_polls"),
            ("consumed_pairs", "DROP TABLE consumed_pairs"),
            ("binding_row", "DELETE FROM binding"),
        ]
        for label, sql in corruptions:
            path = Path(self._tmp.name) / f"partial_{label}.sqlite3"
            store = _seed(path)
            conn = sqlite3.connect(str(path))
            try:
                conn.execute(sql)
                conn.commit()
            finally:
                conn.close()
            for b in (self.binding, other):
                with self.assertRaises(rwi.PersistenceError):
                    rwi.ReviewWebhookIngress(path, b)
            for op in (
                lambda: store.get_latest_poll(7),
                lambda: store.get_observation(7, BASE_A, HEAD_1),
                lambda: store.list_observations(),
                lambda: self._ingest(store, _make_payload(self.binding)),
                lambda: self._poll(store, 7, 2),
            ):
                with self.assertRaises(rwi.PersistenceError):
                    op()
            conn = sqlite3.connect(str(path))
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
                if label == "binding_row":
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM binding").fetchone()[0], 0)
                else:
                    self.assertNotIn(label, tables)
                for tbl in all_tables:
                    if tbl != label and not (label == "binding_row" and tbl == "binding"):
                        self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 1)
            finally:
                conn.close()

        del_path = Path(self._tmp.name) / "deleted.sqlite3"
        del_store = _seed(del_path)
        del_path.unlink()
        for op in (
            lambda: del_store.get_latest_poll(7),
            lambda: self._ingest(del_store, _make_payload(self.binding)),
            lambda: self._poll(del_store, 7, 2),
        ):
            with self.assertRaises(rwi.PersistenceError):
                op()
        self.assertFalse(del_path.exists())

        special = Path(self._tmp.name) / "db #1?mode=ro%20.sqlite3"
        self._poll(rwi.ReviewWebhookIngress(special, self.binding), 7, 1)
        self.assertIsNotNone(rwi.ReviewWebhookIngress(special, self.binding).get_latest_poll(7))


    def test_consumed_poll_requires_both_shas_and_stale_true_suppresses(self) -> None:
        store = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        self._poll(store, 20, 2, head_sha=HEAD_2, observed_at=200)
        before = store.get_latest_poll(20)
        assert before is not None

        for disp in sorted(rwi.POLL_DISPOSITIONS):
            for base_s, head_s in ((None, None), (BASE_A, None), (None, HEAD_1)):
                for c_seen, t_seen in ((True, False), (False, True), (True, None), (None, True)):
                    with self.assertRaises(rwi.ValidationError):
                        self._poll(store, 20, 3, disp, base_sha=base_s, head_sha=head_s, central_seen=c_seen, target_seen=t_seen, observed_at=205)
        self.assertEqual(store.get_latest_poll(20), before)
        obs20 = store.get_observation(20, BASE_A, HEAD_2)
        assert obs20 is not None
        self.assertEqual(obs20.status, "observed_match")

        with self.assertRaises(rwi.ValidationError):
            self._poll(store, 21, 1, "eligible", base_sha=None, head_sha=None)
        for gen, (disp, c_seen, t_seen) in enumerate(
            (("closed", False, False), ("draft", False, None), ("excluded", None, False), ("incomplete", None, None)),
            start=1,
        ):
            res = self._poll(store, 21, gen, disp, base_sha=None, head_sha=None, central_seen=c_seen, target_seen=t_seen, observed_at=210 + gen)
            self.assertEqual(res.outcome, "updated")
            snap = store.get_latest_poll(21)
            assert snap is not None
            self.assertEqual((snap.disposition, snap.base_sha, snap.head_sha, snap.central_seen, snap.target_seen), (disp, None, None, c_seen, t_seen))

        stale_c = self._poll(store, 20, 1, "incomplete", base_sha=BASE_A, head_sha=HEAD_1, central_seen=True, observed_at=150)
        self.assertEqual((stale_c.outcome, stale_c.snapshot_generation, stale_c.head_sha, stale_c.suppressed), ("ignored_stale", 2, HEAD_2, False))
        stale_t = self._poll(store, 20, 1, "closed", base_sha=BASE_B, head_sha=HEAD_3, target_seen=True, observed_at=151)
        self.assertEqual(stale_t.outcome, "ignored_stale")
        self.assertEqual(store.get_latest_poll(20), before)

        reopened = rwi.ReviewWebhookIngress(self.db_path, self.binding)
        self.assertEqual(reopened.get_latest_poll(20), before)
        p22 = self._poll(reopened, 22, 1, base_sha=BASE_A, head_sha=HEAD_1, observed_at=220)
        p23 = self._poll(reopened, 23, 1, base_sha=BASE_B, head_sha=HEAD_3, observed_at=221)
        self.assertTrue(p22.suppressed and p23.suppressed)
        o22 = reopened.get_observation(22, BASE_A, HEAD_1)
        o23 = reopened.get_observation(23, BASE_B, HEAD_3)
        assert o22 is not None and o23 is not None
        self.assertEqual((o22.status, o22.seen_central), ("suppressed", True))
        self.assertEqual((o23.status, o23.seen_target), ("suppressed", True))



if __name__ == "__main__":
    unittest.main()
