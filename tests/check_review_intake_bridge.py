"""Offline unittest suite and finite trace evidence runner for review_intake_bridge."""

from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid

_TESTS_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _TESTS_DIR.parent / "tools"
for _path in (str(_TOOLS_DIR), str(_TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import central_review_hub as hub
import check_central_review_hub as crh
import check_review_webhook_ingress as crwi
import review_intake_bridge as bridge
import review_webhook_ingress as rwi

INSTALLATION_ID = 42
REPO_ID = 1
BASE_A = crh.BASE
HEAD_B = crh.HEAD
HEAD_C = "c" * 40
BASE_D = "d" * 40

EXPECTED_TRACE = (
    "HP 11 00",
    "PH 11 00",
    "DUP 11 00",
    "OLDH 00 11",
    "OLDB 00",
    "MOVE 00",
    "DRAFT 00",
    "UNKNOWN 00",
    "PRIORC 00",
    "PRIORT 00",
    "LOST 10 00",
    "RACE 10 00",
    "CONFLICT 00",
    "ONLY 00",
    "DISABLED 00",
    "ID 00",
    "CUTOFF 00",
    "OTHER 00",
    "LOCK 11",
)

SCENARIO_IDS = tuple(line.split(" ", 1)[0] for line in EXPECTED_TRACE)


def _trusted_binding(repo_id: int = REPO_ID) -> rwi.RepositoryBinding:
    return rwi.RepositoryBinding(
        installation_id=INSTALLATION_ID,
        repository_id=repo_id,
        full_name=crh.TARGET,
    )


def _ingest_pr(
    store: rwi.ReviewWebhookIngress,
    binding: rwi.RepositoryBinding,
    *,
    pr_number: int = 1,
    base_sha: str = BASE_A,
    head_sha: str = HEAD_B,
    action: str = "opened",
    delivery_id: str | None = None,
):
    raw = crwi._make_payload(
        binding,
        pr_number=pr_number,
        action=action,
        base_sha=base_sha,
        head_sha=head_sha,
    )
    return store.ingest_webhook(
        event="pull_request",
        delivery_id=str(uuid.uuid4()) if delivery_id is None else delivery_id,
        signature=crwi._sign(raw, crwi.FAKE_SECRET),
        raw_body=raw,
        secret=crwi.FAKE_SECRET,
    )


def _make_controller(harness: crh.Harness, config: dict, trigger) -> bridge.OfflineIntake:
    return bridge.OfflineIntake(
        deepcopy(config),
        api=harness.api,
        sources=harness.sources,
        lanes=harness.lanes,
        preflight=harness.preflight,
        trigger=trigger,
        now=lambda: crh.NOW,
    )


def _row_keys(harness: crh.Harness, excluded: set[tuple[str, int]]) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
    central = {
        key
        for key, row in harness.memory.checks.items()
        if key not in excluded and key[0] == hub.HUB and row["name"] == hub.LEDGER
    }
    target = {
        key
        for key, row in harness.memory.checks.items()
        if key not in excluded and key[0] == crh.TARGET and row["name"] == hub.RECEIPT
    }
    return central, target


def _run_step(
    harness: crh.Harness,
    config: dict,
    env: dict,
    trigger,
    excluded: set[tuple[str, int]],
) -> tuple[str, dict]:
    before_c, before_t = _row_keys(harness, excluded)
    result = _make_controller(harness, config, trigger).run(dict(env))
    after_c, after_t = _row_keys(harness, excluded)
    digits = f"{len(after_c - before_c)}{len(after_t - before_t)}"
    return digits, result


def _seed_single_row(harness: crh.Harness, *, keep_central: bool) -> None:
    seeded = harness.controller().run(dict(crh.ENV))
    if seeded["status"] != "COMPLETE":
        raise AssertionError(f"seed run failed: {seeded}")
    for key, row in list(harness.memory.checks.items()):
        is_central = key[0] == hub.HUB and row["name"] == hub.LEDGER
        if keep_central and not is_central:
            del harness.memory.checks[key]
        elif not keep_central and is_central:
            del harness.memory.checks[key]
    harness.memory.unread_writes.clear()
    harness.api.reset_mock()
    harness.sources.reset_mock()
    harness.lanes.reset_mock()
    harness.preflight.reset_mock()


def _execute_scenario(
    case_id: str,
    *,
    case: unittest.TestCase | None = None,
    negative: bool = False,
) -> dict:
    assert_case = case if case is not None else unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp:
        harness = crh.Harness(assert_case)
        config = deepcopy(harness.controller().config)
        env = dict(crh.ENV)
        trusted = _trusted_binding()
        store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
        excluded: set[tuple[str, int]] = set()
        hint_default = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)
        digits: list[str] = []
        results: list[dict] = []

        if case_id == "HP":
            _ingest_pr(store, trusted)
            for trig in (hint_default, bridge.POLL):
                d, res = _run_step(harness, config, env, trig, excluded)
                digits.append(d)
                results.append(res)

        elif case_id == "PH":
            d1, r1 = _run_step(harness, config, env, bridge.POLL, excluded)
            _ingest_pr(store, trusted)
            d2, r2 = _run_step(harness, config, env, hint_default, excluded)
            digits.extend((d1, d2))
            results.extend((r1, r2))

        elif case_id == "DUP":
            did = str(uuid.uuid4())
            _ingest_pr(store, trusted, delivery_id=did)
            _ingest_pr(store, trusted, delivery_id=did)
            for _ in range(2):
                d, res = _run_step(harness, config, env, hint_default, excluded)
                digits.append(d)
                results.append(res)

        elif case_id == "OLDH":
            harness.memory.pulls[crh.TARGET] = [crh.pull(number=1, head=HEAD_C)]
            if negative:
                _ingest_pr(store, trusted, head_sha=HEAD_C)
                step1_hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_C)
            else:
                _ingest_pr(store, trusted, head_sha=HEAD_B)
                step1_hint = hint_default
            for trig in (step1_hint, bridge.POLL):
                d, res = _run_step(harness, config, env, trig, excluded)
                digits.append(d)
                results.append(res)

        elif case_id == "OLDB":
            _ingest_pr(store, trusted, base_sha=BASE_D, head_sha=HEAD_B)
            old_base_hint = bridge.NotificationHint(trusted, store, 1, BASE_D, HEAD_B)
            d, res = _run_step(harness, config, env, old_base_hint, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "MOVE":
            _ingest_pr(store, trusted)

            def moved_api(method, path, payload=None):
                if method == "GET" and path == f"/repos/{crh.TARGET}/pulls/1":
                    return crh.pull(number=1, head=HEAD_C), False
                return harness.memory(method, path, payload)

            harness.api.side_effect = moved_api
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "DRAFT":
            harness.memory.pulls[crh.TARGET] = [crh.pull(number=1, head=HEAD_B, draft=True)]
            _ingest_pr(store, trusted)
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "UNKNOWN":
            _ingest_pr(store, trusted)

            def failing_current_api(method, path, payload=None):
                if method == "GET" and path == f"/repos/{crh.TARGET}/pulls/1":
                    raise RuntimeError("simulated current GET failure")
                return harness.memory(method, path, payload)

            harness.api.side_effect = failing_current_api
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "PRIORC":
            _seed_single_row(harness, keep_central=True)
            _ingest_pr(store, trusted)
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "PRIORT":
            _seed_single_row(harness, keep_central=False)
            _ingest_pr(store, trusted)
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "LOST":
            _ingest_pr(store, trusted)
            lost_once = {"done": False}

            def lost_ack_api(method, path, payload=None):
                if (
                    method == "POST"
                    and path == f"/repos/{hub.HUB}/check-runs"
                    and not lost_once["done"]
                ):
                    lost_once["done"] = True
                    harness.memory(method, path, payload)
                    raise RuntimeError("simulated ack loss after persistence")
                return harness.memory(method, path, payload)

            harness.api.side_effect = lost_ack_api
            for trig in (hint_default, bridge.POLL):
                d, res = _run_step(harness, config, env, trig, excluded)
                digits.append(d)
                results.append(res)

        elif case_id == "RACE":
            _ingest_pr(store, trusted)
            injected = {"done": False}

            def race_api(method, path, payload=None):
                response = harness.memory(method, path, payload)
                if (
                    method == "POST"
                    and path == f"/repos/{hub.HUB}/check-runs"
                    and not injected["done"]
                ):
                    injected["done"] = True
                    rival_id = harness.memory.next_id
                    harness.memory.next_id += 1
                    harness.memory.checks[(crh.TARGET, rival_id)] = {
                        "id": rival_id,
                        "name": hub.RECEIPT,
                        "head_sha": HEAD_B,
                        "external_id": f"{BASE_A}:{HEAD_B}",
                        "status": "in_progress",
                        "conclusion": None,
                        "started_at": hub.stamp(crh.NOW),
                        "output": {
                            "title": "Competing reservation",
                            "summary": "competing target row",
                            "text": None,
                            "annotations_count": 0,
                        },
                    }
                    excluded.add((crh.TARGET, rival_id))
                return response

            harness.api.side_effect = race_api
            for trig in (hint_default, bridge.POLL):
                d, res = _run_step(harness, config, env, trig, excluded)
                digits.append(d)
                results.append(res)

        elif case_id == "CONFLICT":
            did = str(uuid.uuid4())
            _ingest_pr(store, trusted, action="opened", delivery_id=did)
            _ingest_pr(store, trusted, action="synchronize", delivery_id=did)
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "ONLY":
            store.record_poll(
                binding=trusted,
                pr_number=1,
                snapshot_generation=1,
                disposition="eligible",
                base_sha=BASE_A,
                head_sha=HEAD_B,
                central_seen=False,
                target_seen=False,
            )
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "DISABLED":
            _ingest_pr(store, trusted)
            disabled_env = {"CENTRAL_REVIEW_ENABLED": "false", "CENTRAL_REVIEW_SINCE": crh.CUTOFF}
            d, res = _run_step(harness, config, env=disabled_env, trigger=hint_default, excluded=excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "ID":
            _ingest_pr(store, trusted)
            harness.memory.repositories = [crh.repository(name=crh.TARGET, identity=REPO_ID + 1)]
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "CUTOFF":
            harness.memory.pulls[crh.TARGET] = [
                crh.pull(number=1, head=HEAD_B, updated=crh.UPDATED, created_at=crh.CUTOFF)
            ]
            _ingest_pr(store, trusted)
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "OTHER":
            harness.memory.pulls[crh.TARGET] = [crh.pull(number=2, head=HEAD_B)]
            _ingest_pr(store, trusted, pr_number=1)
            d, res = _run_step(harness, config, env, hint_default, excluded)
            digits.append(d)
            results.append(res)

        elif case_id == "LOCK":
            _ingest_pr(store, trusted)
            before_c, before_t = _row_keys(harness, excluded)
            barrier = threading.Barrier(2, timeout=5.0)
            thread_results: list[dict] = []
            thread_errors: list[BaseException] = []
            guard = threading.Lock()

            def worker(trig):
                try:
                    barrier.wait()
                    res = _make_controller(harness, config, trig).run(dict(env))
                    with guard:
                        thread_results.append(res)
                except BaseException as exc:
                    with guard:
                        thread_errors.append(exc)

            threads = [
                threading.Thread(target=worker, args=(hint_default,), daemon=True),
                threading.Thread(target=worker, args=(bridge.POLL,), daemon=True),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)
                if thread.is_alive():
                    raise TimeoutError("LOCK worker thread timed out")
            if thread_errors:
                raise thread_errors[0]
            after_c, after_t = _row_keys(harness, excluded)
            digits.append(f"{len(after_c - before_c)}{len(after_t - before_t)}")
            results.extend(thread_results)

        else:
            raise ValueError(f"unknown scenario: {case_id}")

        central_posts = [
            call
            for call in harness.api.call_args_list
            if call.args[:2] == ("POST", f"/repos/{hub.HUB}/check-runs")
        ]
        target_posts = [
            call
            for call in harness.api.call_args_list
            if call.args[:2] == ("POST", f"/repos/{crh.TARGET}/check-runs")
        ]
        return {
            "line": f"{case_id} {' '.join(digits)}",
            "results": results,
            "sources_calls": harness.sources.call_count,
            "lanes_calls": harness.lanes.call_count,
            "central_posts": len(central_posts),
            "target_posts": len(target_posts),
            "ledger_ids": [row["external_id"] for row in harness.ledger()],
            "receipt_ids": [
                row["external_id"]
                for key, row in harness.memory.checks.items()
                if key not in excluded and key[0] == crh.TARGET and row["name"] == hub.RECEIPT
            ],
            "obs": store.get_observation(1, BASE_A, HEAD_B),
        }


def run_trace(*, negative: bool = False, case: unittest.TestCase | None = None) -> list[str]:
    return [_execute_scenario(cid, case=case, negative=negative)["line"] for cid in SCENARIO_IDS]


class ReviewIntakeBridgeTests(unittest.TestCase):
    def test_frozen_trace_matches_expected_and_side_effects(self):
        expected_map = {line.split(" ", 1)[0]: line for line in EXPECTED_TRACE}
        expected_b = rwi.compute_pair_keys(crh.TARGET, BASE_A, HEAD_B)
        expected_c = rwi.compute_pair_keys(crh.TARGET, BASE_A, HEAD_C)
        blocked_no_writes = {
            "OLDB",
            "MOVE",
            "DRAFT",
            "UNKNOWN",
            "PRIORC",
            "PRIORT",
            "CONFLICT",
            "ONLY",
            "DISABLED",
            "ID",
            "CUTOFF",
            "OTHER",
        }

        actual_lines = []
        for cid in SCENARIO_IDS:
            outcome = _execute_scenario(cid, case=self, negative=False)
            actual_lines.append(outcome["line"])
            self.assertEqual(outcome["line"], expected_map[cid], msg=cid)

            if cid in blocked_no_writes:
                self.assertEqual(outcome["sources_calls"], 0, msg=cid)
                self.assertEqual(outcome["lanes_calls"], 0, msg=cid)
                self.assertEqual(outcome["central_posts"], 0, msg=cid)
                self.assertEqual(outcome["target_posts"], 0, msg=cid)

            if cid in ("HP", "PH", "DUP", "LOCK"):
                self.assertEqual(len(outcome["results"]), 2, msg=cid)
                for res in outcome["results"]:
                    self.assertEqual(res["status"], "COMPLETE", msg=cid)
                    self.assertEqual(res["failed_or_unknown"], 0, msg=cid)
                self.assertEqual(outcome["sources_calls"], 1, msg=cid)
                self.assertEqual(outcome["lanes_calls"], len(hub.LANES), msg=cid)
                self.assertEqual(outcome["central_posts"], 1, msg=cid)
                self.assertEqual(outcome["target_posts"], 1, msg=cid)
                self.assertEqual(outcome["ledger_ids"], [expected_b[0]], msg=cid)
                self.assertEqual(outcome["receipt_ids"], [expected_b[1]], msg=cid)

            if cid == "OLDH":
                self.assertEqual(outcome["sources_calls"], 1)
                self.assertEqual(outcome["lanes_calls"], len(hub.LANES))
                self.assertEqual(outcome["ledger_ids"], [expected_c[0]])
                self.assertEqual(outcome["receipt_ids"], [expected_c[1]])

            if cid in ("LOST", "RACE"):
                self.assertEqual(outcome["results"][0]["status"], "BLOCKED_OR_UNKNOWN", msg=cid)
                self.assertEqual(outcome["results"][1]["status"], "COMPLETE", msg=cid)
                self.assertEqual(outcome["central_posts"], 1, msg=cid)
                self.assertEqual(outcome["target_posts"], 0, msg=cid)
                self.assertEqual(outcome["sources_calls"], 0, msg=cid)
                self.assertEqual(outcome["lanes_calls"], 0, msg=cid)
                self.assertEqual(outcome["ledger_ids"], [expected_b[0]], msg=cid)

            if cid == "CONFLICT":
                self.assertIsNotNone(outcome["obs"])
                self.assertEqual(outcome["obs"].status, "quarantined")
                self.assertTrue(outcome["obs"].has_conflicted_receipt)

            if cid == "ONLY":
                self.assertIsNotNone(outcome["obs"])
                self.assertEqual(outcome["obs"].status, "observed_match")
                self.assertEqual(outcome["obs"].receipt_count, 0)

            if cid == "DISABLED":
                self.assertEqual(outcome["results"][0]["status"], "DISABLED")

            if cid == "MOVE":
                self.assertEqual(outcome["results"][0].get("deferred"), 1)

        self.assertEqual(tuple(actual_lines), EXPECTED_TRACE)

    def test_negative_injection_detects_oldh_mismatch_only(self):
        negative_lines = run_trace(negative=True, case=self)
        diffs = [
            (exp, got)
            for exp, got in zip(EXPECTED_TRACE, negative_lines, strict=True)
            if exp != got
        ]
        self.assertEqual(diffs, [("OLDH 00 11", "OLDH 11 00")])

    def test_invalid_triggers_explicit_env_fresh_controller_and_no_one_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            trusted = _trusted_binding()
            store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)

            for bad_trigger in (None, "poll", {}, 123):
                with self.assertRaises(TypeError):
                    _make_controller(harness, config, bad_trigger)

            with self.assertRaises(ValueError):
                bridge.NotificationHint(trusted, store, True, BASE_A, HEAD_B)
            with self.assertRaises(ValueError):
                bridge.NotificationHint(trusted, store, 0, BASE_A, HEAD_B)
            with self.assertRaises(ValueError):
                bridge.NotificationHint(trusted, store, 1, "bad", HEAD_B)
            with self.assertRaises(TypeError):
                bridge.NotificationHint(trusted, object(), 1, BASE_A, HEAD_B)

            ctrl = _make_controller(harness, config, bridge.POLL)
            with self.assertRaises(TypeError):
                ctrl.run(None)
            with self.assertRaises(TypeError):
                ctrl.run(os.environ)
            with self.assertRaises(NotImplementedError):
                ctrl.prepare_one_shot({})
            with self.assertRaises(ValueError):
                ctrl._run_targets([], crh.NOW, Path("/offline/opencodereview"), authorization={"x": 1})

            first = ctrl.run(dict(crh.ENV))
            self.assertEqual(first["status"], "COMPLETE")
            with self.assertRaises(RuntimeError):
                ctrl.run(dict(crh.ENV))

    def test_strict_repo_id_type_binding_mismatch_and_missing_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            trusted = _trusted_binding(REPO_ID)
            other_binding = _trusted_binding(REPO_ID + 10)
            store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)

            missing_hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)
            res_missing = _make_controller(harness, config, missing_hint).run(dict(crh.ENV))
            self.assertEqual(res_missing["status"], "BLOCKED_OR_UNKNOWN")

            _ingest_pr(store, trusted)
            bad_bind_hint = bridge.NotificationHint(other_binding, store, 1, BASE_A, HEAD_B)
            res_bind = _make_controller(harness, config, bad_bind_hint).run(dict(crh.ENV))
            self.assertEqual(res_bind["status"], "BLOCKED_OR_UNKNOWN")

            harness.memory.repositories = [crh.repository(name=crh.TARGET, identity=True)]
            res_bool_id = _make_controller(harness, config, missing_hint).run(dict(crh.ENV))
            self.assertEqual(res_bool_id["status"], "BLOCKED_OR_UNKNOWN")

            self.assertEqual(harness.ledger(), [])
            self.assertEqual(harness.receipts(), [])
            self.assertEqual(harness.sources.call_count, 0)
            self.assertEqual(harness.lanes.call_count, 0)

    def test_no_observer_mutation_and_cross_pr_reservation_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            trusted = _trusted_binding()
            store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
            _ingest_pr(store, trusted, pr_number=1)
            before_obs = store.get_observation(1, BASE_A, HEAD_B)
            before_all = store.list_observations()

            hint1 = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)
            res1 = _make_controller(harness, config, hint1).run(dict(crh.ENV))
            self.assertEqual(res1["status"], "COMPLETE")
            self.assertEqual(store.get_observation(1, BASE_A, HEAD_B), before_obs)
            self.assertEqual(store.list_observations(), before_all)

            harness.memory.pulls[crh.TARGET].append(crh.pull(number=2, head=HEAD_B))
            _ingest_pr(store, trusted, pr_number=2)
            hint2 = bridge.NotificationHint(trusted, store, 2, BASE_A, HEAD_B)
            res2 = _make_controller(harness, config, hint2).run(dict(crh.ENV))
            self.assertEqual(res2["status"], "COMPLETE")
            self.assertEqual(len(harness.ledger()), 1)
            self.assertEqual(len(harness.receipts()), 1)
            self.assertEqual(harness.sources.call_count, 1)

    def test_fresh_invocation_recovers_after_failed_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            trusted = _trusted_binding()
            store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
            _ingest_pr(store, trusted)
            hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)

            def broken_api(method, path, payload=None):
                if method == "GET" and path == f"/repos/{crh.TARGET}":
                    raise RuntimeError("transient repo read failure")
                return harness.memory(method, path, payload)

            harness.api.side_effect = broken_api
            first = _make_controller(harness, config, hint).run(dict(crh.ENV))
            self.assertEqual(first["status"], "BLOCKED_OR_UNKNOWN")
            self.assertEqual(harness.ledger(), [])
            self.assertEqual(harness.receipts(), [])

            harness.api.side_effect = harness.memory
            second = _make_controller(harness, config, hint).run(dict(crh.ENV))
            self.assertEqual(second["status"], "COMPLETE")
            self.assertEqual(len(harness.ledger()), 1)
            self.assertEqual(len(harness.receipts()), 1)

    def test_serialization_no_overlap_and_bounded_error_propagation(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            trusted = _trusted_binding()
            store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
            _ingest_pr(store, trusted)
            hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)

            state = {"active": 0, "max_active": 0}
            meter = threading.Lock()

            def metered_api(method, path, payload=None):
                with meter:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])
                try:
                    time.sleep(0.005)
                    return harness.memory(method, path, payload)
                finally:
                    with meter:
                        state["active"] -= 1

            harness.api.side_effect = metered_api
            barrier = threading.Barrier(2, timeout=5.0)
            errors: list[BaseException] = []

            def run_worker(trig):
                try:
                    barrier.wait()
                    res = _make_controller(harness, config, trig).run(dict(crh.ENV))
                    with result_lock:
                        results.append(res)
                except BaseException as exc:
                    with result_lock:
                        errors.append(exc)

            results: list[dict] = []
            result_lock = threading.Lock()
            threads = [
                threading.Thread(target=run_worker, args=(hint,), daemon=True),
                threading.Thread(target=run_worker, args=(bridge.POLL,), daemon=True),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)
                self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            for res in results:
                self.assertEqual(res["status"], "COMPLETE")
                self.assertEqual(res["failed_or_unknown"], 0)
            self.assertEqual(state["max_active"], 1)
            self.assertEqual(len(harness.ledger()), 1)
            self.assertEqual(len(harness.receipts()), 1)

            captured: list[BaseException] = []

            def failing_worker():
                try:
                    _make_controller(harness, config, bridge.POLL).run(None)
                except BaseException as exc:
                    captured.append(exc)

            err_thread = threading.Thread(target=failing_worker, daemon=True)
            err_thread.start()
            err_thread.join(timeout=5.0)
            self.assertFalse(err_thread.is_alive())
            self.assertEqual(len(captured), 1)
            self.assertIsInstance(captured[0], TypeError)


import dataclasses
from unittest import mock

EXPECTED_ID_TRACE = (
    "GOOD 11",
    "SWAP 00",
    "MISS 00",
    "BOOL 00",
    "STR 00",
    "FLOAT 00",
    "ZERO 00",
    "NAME 00",
)
ID_CASE_IDS = tuple(line.split(" ", 1)[0] for line in EXPECTED_ID_TRACE)


def _execute_id_case(case_id: str, *, case: unittest.TestCase | None = None) -> dict:
    assert_case = case if case is not None else unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp:
        harness = crh.Harness(assert_case)
        config = deepcopy(harness.controller().config)
        env = dict(crh.ENV)
        trusted = _trusted_binding(REPO_ID)
        store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
        _ingest_pr(store, trusted)
        hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)
        target_repo_path = f"/repos/{crh.TARGET}"
        repo_gets = {"count": 0}

        def recheck_api(method, path, payload=None):
            result, more = harness.memory(method, path, payload)
            if method == "GET" and path == target_repo_path:
                repo_gets["count"] += 1
                if repo_gets["count"] == 2:
                    result = deepcopy(result)
                    if case_id == "GOOD":
                        result["id"] = REPO_ID
                    elif case_id == "SWAP":
                        result["id"] = REPO_ID + 1
                    elif case_id == "MISS":
                        result.pop("id", None)
                    elif case_id == "BOOL":
                        result["id"] = True
                    elif case_id == "STR":
                        result["id"] = "1"
                    elif case_id == "FLOAT":
                        result["id"] = 1.0
                    elif case_id == "ZERO":
                        result["id"] = 0
                    elif case_id == "NAME":
                        result["full_name"] = f"{crh.TARGET}-other"
                    else:
                        raise ValueError(f"unknown id case: {case_id}")
            return result, more

        harness.api.side_effect = recheck_api
        digits, res = _run_step(harness, config, env, hint, set())
        all_posts = [
            call for call in harness.api.call_args_list if call.args and call.args[0] == "POST"
        ]
        central_posts = [
            call
            for call in all_posts
            if call.args[:2] == ("POST", f"/repos/{hub.HUB}/check-runs")
        ]
        target_posts = [
            call
            for call in all_posts
            if call.args[:2] == ("POST", f"/repos/{crh.TARGET}/check-runs")
        ]
        return {
            "line": f"{case_id} {digits}",
            "result": res,
            "repo_gets": repo_gets["count"],
            "all_posts": len(all_posts),
            "central_posts": len(central_posts),
            "target_posts": len(target_posts),
            "sources_calls": harness.sources.call_count,
            "lanes_calls": harness.lanes.call_count,
            "ledger_count": len(harness.ledger()),
            "receipt_count": len(harness.receipts()),
        }


def id_trace(*, case: unittest.TestCase | None = None) -> list[str]:
    return [_execute_id_case(cid, case=case)["line"] for cid in ID_CASE_IDS]


class ReviewIntakeBridgeV2Tests(unittest.TestCase):
    def test_second_read_id_and_name_recheck_trace_and_effects(self):
        expected_map = {line.split(" ", 1)[0]: line for line in EXPECTED_ID_TRACE}
        actual_lines = []
        for cid in ID_CASE_IDS:
            outcome = _execute_id_case(cid, case=self)
            actual_lines.append(outcome["line"])
            self.assertEqual(outcome["line"], expected_map[cid], msg=cid)
            res = outcome["result"]
            if cid == "GOOD":
                self.assertEqual(res["status"], "COMPLETE", msg=cid)
                self.assertEqual(res["failed_or_unknown"], 0, msg=cid)
                self.assertEqual(outcome["central_posts"], 1, msg=cid)
                self.assertEqual(outcome["target_posts"], 1, msg=cid)
                self.assertEqual(outcome["ledger_count"], 1, msg=cid)
                self.assertEqual(outcome["receipt_count"], 1, msg=cid)
                self.assertEqual(outcome["sources_calls"], 1, msg=cid)
                self.assertEqual(outcome["lanes_calls"], len(hub.LANES), msg=cid)
            else:
                self.assertEqual(res["status"], "BLOCKED_OR_UNKNOWN", msg=cid)
                self.assertGreater(res["failed_or_unknown"], 0, msg=cid)
                self.assertEqual(outcome["repo_gets"], 2, msg=cid)
                self.assertEqual(outcome["all_posts"], 0, msg=cid)
                self.assertEqual(outcome["central_posts"], 0, msg=cid)
                self.assertEqual(outcome["target_posts"], 0, msg=cid)
                self.assertEqual(outcome["ledger_count"], 0, msg=cid)
                self.assertEqual(outcome["receipt_count"], 0, msg=cid)
                self.assertEqual(outcome["sources_calls"], 0, msg=cid)
                self.assertEqual(outcome["lanes_calls"], 0, msg=cid)
        self.assertEqual(tuple(actual_lines), EXPECTED_ID_TRACE)
        self.assertEqual(tuple(id_trace(case=self)), EXPECTED_ID_TRACE)

    def test_poll_unchanged_and_no_extra_repo_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            target_repo_path = f"/repos/{crh.TARGET}"
            poll_gets = {"count": 0}

            def poll_api(method, path, payload=None):
                result, more = harness.memory(method, path, payload)
                if method == "GET" and path == target_repo_path:
                    poll_gets["count"] += 1
                    result = deepcopy(result)
                    result["id"] = REPO_ID + 1
                return result, more

            harness.api.side_effect = poll_api
            poll_ctrl = _make_controller(harness, config, bridge.POLL)
            self.assertIs(poll_ctrl.api, harness.api)
            poll_res = poll_ctrl.run(dict(crh.ENV))
            self.assertEqual(poll_res["status"], "COMPLETE")
            self.assertEqual(poll_res["failed_or_unknown"], 0)
            self.assertEqual(len(harness.ledger()), 1)
            self.assertEqual(len(harness.receipts()), 1)

            good = _execute_id_case("GOOD", case=self)
            self.assertEqual(good["repo_gets"], poll_gets["count"] + 1)

    def test_real_delivered_observed_match_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = crh.Harness(self)
            config = deepcopy(harness.controller().config)
            trusted = _trusted_binding(REPO_ID)
            store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
            _ingest_pr(store, trusted)
            store.record_poll(
                binding=trusted,
                pr_number=1,
                snapshot_generation=1,
                disposition="eligible",
                base_sha=BASE_A,
                head_sha=HEAD_B,
                central_seen=False,
                target_seen=False,
            )
            obs = store.get_observation(1, BASE_A, HEAD_B)
            self.assertIsNotNone(obs)
            self.assertEqual(obs.status, "observed_match")
            self.assertEqual(obs.receipt_count, 1)
            self.assertEqual(len(obs.delivery_ids), 1)
            self.assertIsNotNone(obs.first_receipt_at)

            hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)
            ctrl = _make_controller(harness, config, hint)
            self.assertIsNot(ctrl.api, harness.api)
            res = ctrl.run(dict(crh.ENV))
            self.assertEqual(res["status"], "COMPLETE")
            self.assertEqual(res["failed_or_unknown"], 0)
            self.assertEqual(len(harness.ledger()), 1)
            self.assertEqual(len(harness.receipts()), 1)
            self.assertEqual(harness.sources.call_count, 1)
            self.assertEqual(harness.lanes.call_count, len(hub.LANES))

    def test_suppressed_poll_conflicted_and_observation_read_failure_reject(self):
        for mode in ("suppressed", "poll_conflicted", "read_error"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                harness = crh.Harness(self)
                config = deepcopy(harness.controller().config)
                trusted = _trusted_binding(REPO_ID)
                store = rwi.ReviewWebhookIngress(Path(tmp) / "ingress.sqlite3", trusted)
                _ingest_pr(store, trusted)
                base_obs = store.get_observation(1, BASE_A, HEAD_B)
                self.assertIsNotNone(base_obs)
                hint = bridge.NotificationHint(trusted, store, 1, BASE_A, HEAD_B)

                if mode == "suppressed":
                    patcher = mock.patch.object(
                        store,
                        "get_observation",
                        return_value=dataclasses.replace(base_obs, suppressed=True),
                    )
                elif mode == "poll_conflicted":
                    patcher = mock.patch.object(
                        store,
                        "get_observation",
                        return_value=dataclasses.replace(base_obs, poll_conflicted=True),
                    )
                else:
                    patcher = mock.patch.object(
                        store,
                        "get_observation",
                        side_effect=RuntimeError("observation read failed"),
                    )

                with patcher:
                    res = _make_controller(harness, config, hint).run(dict(crh.ENV))

                posts = [
                    call
                    for call in harness.api.call_args_list
                    if call.args and call.args[0] == "POST"
                ]
                self.assertEqual(res["status"], "BLOCKED_OR_UNKNOWN")
                self.assertGreater(res["failed_or_unknown"], 0)
                self.assertEqual(posts, [])
                self.assertEqual(harness.ledger(), [])
                self.assertEqual(harness.receipts(), [])
                self.assertEqual(harness.sources.call_count, 0)
                self.assertEqual(harness.lanes.call_count, 0)


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "trace":
        sys.stdout.write("\n".join(run_trace(negative=False)) + "\n")
    elif len(sys.argv) == 2 and sys.argv[1] == "negative":
        sys.stdout.write("\n".join(run_trace(negative=True)) + "\n")
    else:
        unittest.main()
