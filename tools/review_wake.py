"""Wake v1: opt-in, offline-only, serial local wake adapter. No live wiring."""
from __future__ import annotations

import review_intake_bridge as b
import review_webhook_ingress as i

WAKE_ACTIONS = frozenset({"opened", "reopened", "synchronize", "ready_for_review"})


def _has_delivery(obs, delivery_id):
    return delivery_id in tuple(obs.delivery_ids)


class LocalWake:
    """Single owner of a trusted store plus injected deps. Sticky stop, no reset."""

    def __init__(self, store, config, environ, *, api, sources, lanes, preflight, now, enabled=False):
        self.store, self.config, self.environ = store, config, dict(environ)
        self.deps = dict(api=api, sources=sources, lanes=lanes, preflight=preflight, now=now)
        self.enabled = enabled is True
        self.fresh = None
        self.stopped = False
        self._busy = False
        self._pinned_poll_store = self.store
        self._pinned_poll_binding = getattr(self.store, "binding", None)

    def _enter(self):
        if self._busy:
            raise RuntimeError("LocalWake is serial")
        if self.stopped:
            return False
        self._busy = True
        return True

    def _stop(self):
        self.stopped = True
        return "stopped"

    def _run(self, trigger):
        try:
            if trigger is b.POLL:
                pinned_binding = self._pinned_poll_binding
                if (
                    self.store is not self._pinned_poll_store
                    or not _poll_binding_ok(pinned_binding)
                    or getattr(self.store, "binding", None) != pinned_binding
                ):
                    raise RuntimeError("poll binding is not the pinned store binding")
                out = ConsumptionAwarePollIntake(
                    self.config,
                    trigger=trigger,
                    store=self._pinned_poll_store,
                    binding=pinned_binding,
                    **self.deps,
                ).run(dict(self.environ))
            else:
                out = b.OfflineIntake(self.config, trigger=trigger, **self.deps).run(dict(self.environ))
            status, bad = out["status"], out["failed_or_unknown"]
        except Exception:
            return self._stop()
        if status in ("COMPLETE", "DISABLED") and type(bad) is int and bad == 0:
            return status.lower()
        return self._stop()

    def receive(self, event):
        if not self._enter():
            return "stopped"
        try:
            return self._receive(event)
        finally:
            self._busy = False

    def _receive(self, event):
        try:
            r = self.store.ingest_webhook(**event)
        except (i.ValidationError, i.BindingMismatchError):
            return "rejected"
        except Exception:
            return self._stop()
        if r.decision == "quarantine":
            return "rejected"
        if r.decision == "duplicate_noop":
            return "duplicate"
        if r.decision != "accept_new":
            return self._stop()
        if r.action not in WAKE_ACTIONS:
            return "ignored"
        did = event.get("delivery_id")
        if r.delivery_id != did:
            return self._stop()
        try:
            obs = self.store.get_observation(r.pr_number, r.base_sha, r.head_sha)
        except Exception:
            return self._stop()
        if obs is None or not _has_delivery(obs, did):
            return self._stop()
        if self.enabled and obs.status in ("draft", "closed", "stale") and self.fresh is not None:
            try:
                obs = _refresh(self, r, obs, did)
            except Exception:
                return self._stop()
            if obs is None:
                return "deferred"
        if not _may_check(r, obs):
            return "deferred"
        if not self.enabled:
            return "recorded"
        return self._run(b.NotificationHint(self.store.binding, self.store, r.pr_number, r.base_sha, r.head_sha))

    def poll(self):
        if not self._enter():
            return "stopped"
        try:
            return self._run(b.POLL) if self.enabled else "recorded"
        finally:
            self._busy = False


def _may_check(r, obs):
    """Offline observation-to-check eligibility projection; not review authorization."""
    return (
        obs.status in ("pending", "observed_match")
        and r.conflicted is False
        and obs.has_conflicted_receipt is False
        and obs.poll_conflicted is False
        and obs.suppressed is False
        and obs.seen_central is False
        and obs.seen_target is False
    )


def _refresh(self, r, obs, did):
    def _fail(msg):
        raise RuntimeError("fresh refresh stopped: " + msg)

    def _sha(v):
        return type(v) is str and len(v) == 40 and all(ch in "0123456789abcdef" for ch in v)

    for flag in (
        r.conflicted,
        obs.has_conflicted_receipt,
        obs.poll_conflicted,
        obs.suppressed,
        obs.seen_central,
        obs.seen_target,
    ):
        if flag is not False:
            return None

    if type(obs.status) is not str or obs.status not in ("draft", "closed", "stale"):
        _fail("status")
    fresh = self.fresh
    if fresh is None or not callable(fresh):
        _fail("adapter")
    if type(did) is not str or not did:
        _fail("delivery id")

    store = self.store
    if store is None:
        _fail("store")
    binding = store.binding
    if binding is None:
        _fail("binding")
    p = r.pr_number
    a = r.base_sha
    h = r.head_sha
    g = obs.poll_generation
    if type(p) is not int or p < 1:
        _fail("pr number")
    if not _sha(a) or not _sha(h):
        _fail("pair")
    if type(g) is not int or g < 1 or g > 2 ** 63 - 2:
        _fail("generation")
    keys = i.compute_pair_keys(binding.full_name, a, h)
    if type(keys) is not tuple:
        keys = tuple(keys)
    if len(keys) != 2:
        _fail("keys")

    def _ident(o):
        return (
            o is not None
            and type(o.pr_number) is int
            and o.pr_number == p
            and o.base_sha == a
            and o.head_sha == h
            and (o.central_key, o.target_key) == keys
            and did in o.delivery_ids
        )

    def _obs_snap(o):
        return (
            o.status,
            o.pr_number,
            o.base_sha,
            o.head_sha,
            o.central_key,
            o.target_key,
            frozenset(o.delivery_ids),
            o.poll_generation,
            o.has_conflicted_receipt,
            o.poll_conflicted,
            o.suppressed,
            o.seen_central,
            o.seen_target,
        )

    def _poll_snap(q):
        return (
            q.pr_number,
            q.snapshot_generation,
            q.disposition,
            q.base_sha,
            q.head_sha,
            q.central_seen,
            q.target_seen,
            q.conflicted,
        )

    if not _ident(obs):
        _fail("original observation identity")
    obs_snap = _obs_snap(obs)

    old = store.get_latest_poll(p)
    if old is None:
        _fail("missing poll")
    if type(old.snapshot_generation) is not int or old.snapshot_generation != g:
        _fail("poll generation")
    if old.conflicted is not False:
        _fail("poll conflicted")
    old_snap = _poll_snap(old)
    n = g + 1

    def _same_owner():
        if self.store is not store:
            _fail("store changed")
        nb = store.binding
        if nb is not binding and nb != binding:
            _fail("binding changed")
        if self.fresh is not fresh:
            _fail("adapter changed")

    res = fresh(binding, p, a, h, n, did)

    if type(res) is not tuple or len(res) != 8:
        _fail("adapter result shape")
    rb, rp, rn, cb, ch, disp, cs, ts = res
    if rb is not binding:
        _fail("binding echo")
    if type(rp) is not int or rp != p:
        _fail("pr echo")
    if type(rn) is not int or rn != n:
        _fail("generation echo")
    if not _sha(cb) or not _sha(ch):
        _fail("current pair")
    if type(cs) is not bool or type(ts) is not bool:
        _fail("seen flags")
    if type(disp) is not str or disp not in ("eligible", "draft", "closed", "excluded"):
        _fail("disposition")

    _same_owner()
    reread_old = store.get_latest_poll(p)
    if reread_old is None or _poll_snap(reread_old) != old_snap:
        _fail("poll raced")
    reread_obs = store.get_observation(p, a, h)
    if reread_obs is None or _obs_snap(reread_obs) != obs_snap:
        _fail("observation raced")

    rec = store.record_poll(
        binding=binding,
        pr_number=p,
        snapshot_generation=n,
        disposition=disp,
        base_sha=cb,
        head_sha=ch,
        central_seen=cs,
        target_seen=ts,
    )
    if rec is None:
        _fail("record result")
    if rec.outcome != "updated" or rec.conflicted is not False:
        _fail("record outcome")
    if (
        type(rec.pr_number) is not int
        or rec.pr_number != p
        or type(rec.snapshot_generation) is not int
        or rec.snapshot_generation != n
        or rec.base_sha != cb
        or rec.head_sha != ch
        or rec.disposition != disp
    ):
        _fail("record echo")

    latest = store.get_latest_poll(p)
    if latest is None:
        _fail("latest poll missing")
    if (
        type(latest.pr_number) is not int
        or latest.pr_number != p
        or type(latest.snapshot_generation) is not int
        or latest.snapshot_generation != n
        or latest.base_sha != cb
        or latest.head_sha != ch
        or latest.disposition != disp
        or latest.central_seen is not cs
        or latest.target_seen is not ts
        or latest.conflicted is not False
    ):
        _fail("latest poll mismatch")

    newobs = store.get_observation(p, a, h)
    if not _ident(newobs):
        _fail("final observation identity")
    if type(newobs.poll_generation) is not int or newobs.poll_generation != n:
        _fail("final observation generation")
    if newobs.has_conflicted_receipt is not False or newobs.poll_conflicted is not False:
        _fail("final observation conflicted")

    _same_owner()

    if (
        (cb, ch) != (a, h)
        or disp != "eligible"
        or cs
        or ts
        or newobs.suppressed is not False
        or newobs.seen_central is not False
        or newobs.seen_target is not False
    ):
        return None
    if newobs.status != "observed_match":
        _fail("final status")
    if not _may_check(r, newobs):
        _fail("final guard")
    return newobs


_HEX_DIGITS = frozenset("0123456789abcdef")


def _poll_binding_ok(binding):
    if not isinstance(binding, i.RepositoryBinding):
        return False
    full_name = binding.full_name
    repository_id = binding.repository_id
    return (
        type(full_name) is str
        and full_name != ""
        and type(repository_id) is int
        and repository_id > 0
    )


def _hex40(value):
    return type(value) is str and len(value) == 40 and all(ch in _HEX_DIGITS for ch in value)


def _check_pinned_repository(result, binding):
    if type(result) is not tuple or len(result) != 2:
        raise RuntimeError("repository response shape")
    body = result[0]
    if not isinstance(body, dict):
        raise RuntimeError("repository response body")
    full_name = body.get("full_name")
    if type(full_name) is not str or full_name != binding.full_name:
        raise RuntimeError("repository full_name mismatch")
    repository_id = body.get("id")
    if type(repository_id) is not int or repository_id <= 0 or repository_id != binding.repository_id:
        raise RuntimeError("repository id mismatch")


def _pinned_repository_api(api, binding):
    def guarded(method, path, *args, **kwargs):
        if not _poll_binding_ok(binding):
            raise RuntimeError("unknown poll binding")
        result = api(method, path, *args, **kwargs)
        if str(method).upper() == "GET" and path == "/repos/" + binding.full_name:
            _check_pinned_repository(result, binding)
        return result

    return guarded


def _consumed(conn, binding, base, head):
    if not _poll_binding_ok(binding) or not _hex40(base) or not _hex40(head):
        raise ValueError("invalid consumption query")
    rows = conn.execute(
        "SELECT central_key,target_key,seen_central,seen_target "
        "FROM consumed_pairs WHERE base_sha=? AND head_sha=?",
        (base, head),
    ).fetchall()
    if type(rows) is not list:
        raise ValueError("consumption rows")
    if not rows:
        return False
    if len(rows) != 1:
        raise ValueError("duplicate consumption evidence")
    row = rows[0]
    if type(row) is not tuple or len(row) != 4:
        raise ValueError("consumption row shape")
    central_key, target_key, seen_central, seen_target = row
    keys = i.compute_pair_keys(binding.full_name, base, head)
    if type(keys) is not tuple or len(keys) != 2 or keys[0] is None or keys[1] is None:
        raise ValueError("pair keys")
    if (
        type(central_key) is not type(keys[0])
        or type(target_key) is not type(keys[1])
        or central_key != keys[0]
        or target_key != keys[1]
    ):
        raise ValueError("consumption keys mismatch")
    for flag in (seen_central, seen_target):
        if type(flag) is not int or flag not in (0, 1):
            raise ValueError("consumption flag")
    if seen_central == 0 and seen_target == 0:
        raise ValueError("empty consumption evidence")
    return True


class ConsumptionAwarePollIntake(b.OfflineIntake):
    def __init__(self, config, *, trigger, api, sources, lanes, preflight, now, store=None, binding=None):
        super().__init__(
            config,
            trigger=trigger,
            api=_pinned_repository_api(api, binding),
            sources=sources,
            lanes=lanes,
            preflight=preflight,
            now=now,
        )
        self._consumption_trigger = trigger
        self._consumption_store = store
        self._consumption_binding = binding

    def _run_targets(self, candidates, since, binary, authorization=None, authorization_deadline=None):
        if self._consumption_trigger is not b.POLL:
            raise RuntimeError("consumption filter is poll-only")
        if authorization is not None or authorization_deadline is not None:
            raise RuntimeError("authorization refused on poll")
        store = self._consumption_store
        binding = self._consumption_binding
        if store is None or not _poll_binding_ok(binding) or getattr(store, "binding", None) != binding:
            raise RuntimeError("unknown poll binding")
        if not isinstance(candidates, (list, tuple)):
            raise RuntimeError("candidates shape")
        checked = []
        for candidate in candidates:
            if type(candidate) is not tuple or len(candidate) != 5:
                raise RuntimeError("candidate shape")
            _updated, repo, pr, base, head = candidate
            if type(repo) is not str or repo != binding.full_name:
                raise RuntimeError("candidate repository mismatch")
            if type(pr) is not int or pr <= 0:
                raise RuntimeError("candidate pull number")
            if not _hex40(base) or not _hex40(head):
                raise RuntimeError("candidate sha")
            checked.append(candidate)
        kept = []
        with store._read_tx() as conn:
            if store._verify_binding(conn) is False:
                raise RuntimeError("store binding mismatch")
            for candidate in checked:
                consumed = _consumed(conn, binding, candidate[3], candidate[4])
                if type(consumed) is not bool:
                    raise RuntimeError("unknown consumption evidence")
                if not consumed:
                    kept.append(candidate)
        filtered = kept if isinstance(candidates, list) else tuple(kept)
        return super()._run_targets(filtered, since, binary)
