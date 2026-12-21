"""Offline-only serialized intake adapter over central_review_hub.Hub."""

from __future__ import annotations

from dataclasses import dataclass
import re
import threading

import central_review_hub as hub
import review_webhook_ingress as rwi
from _central_review_hub_support import eligible_repo

__all__ = ["POLL", "NotificationHint", "OfflineIntake"]

_HEX40 = re.compile(r"[0-9a-f]{40}")
_ALLOWED_STATUSES = frozenset(("pending", "observed_match"))
_BRIDGE_LOCK = threading.Lock()


class _PollTrigger:
    __slots__ = ()

    def __repr__(self) -> str:
        return "POLL"


POLL = _PollTrigger()


@dataclass(frozen=True, slots=True)
class NotificationHint:
    """Explicit trusted notification hint; never grants execution permission."""

    binding: rwi.RepositoryBinding
    store: rwi.ReviewWebhookIngress
    pr_number: int
    base_sha: str
    head_sha: str

    def __post_init__(self) -> None:
        _validate_trigger(self)


def _validate_trigger(trigger: object) -> _PollTrigger | NotificationHint:
    if trigger is POLL:
        return trigger
    if not isinstance(trigger, NotificationHint):
        raise TypeError("trigger must be POLL or NotificationHint")
    if not isinstance(trigger.binding, rwi.RepositoryBinding):
        raise TypeError("hint.binding must be RepositoryBinding")
    if not isinstance(trigger.store, rwi.ReviewWebhookIngress):
        raise TypeError("hint.store must be ReviewWebhookIngress")
    if type(trigger.pr_number) is not int or trigger.pr_number <= 0:
        raise ValueError("hint.pr_number must be a positive int")
    if type(trigger.base_sha) is not str or _HEX40.fullmatch(trigger.base_sha) is None:
        raise ValueError("hint.base_sha must be 40 lowercase hex chars")
    if type(trigger.head_sha) is not str or _HEX40.fullmatch(trigger.head_sha) is None:
        raise ValueError("hint.head_sha must be 40 lowercase hex chars")
    return trigger


def _wrap_notification_api(api, trigger):
    if trigger is POLL:
        return api
    binding = trigger.binding
    target_path = f"/repos/{binding.full_name}"

    def checked_api(method, path, *args, **kwargs):
        response = api(method, path, *args, **kwargs)
        if method == "GET" and path == target_path:
            if not isinstance(response, tuple) or len(response) != 2:
                raise ValueError("current repository binding mismatch")
            result = response[0]
            if not isinstance(result, dict):
                raise ValueError("current repository binding mismatch")
            full_name = result.get("full_name")
            repo_id = result.get("id")
            if (
                type(full_name) is not str
                or full_name != binding.full_name
                or type(repo_id) is not int
                or repo_id <= 0
                or repo_id != binding.repository_id
            ):
                raise ValueError("current repository binding mismatch")
        return response

    return checked_api


class OfflineIntake(hub.Hub):
    """Single-use offline controller adapter with serialized trigger execution."""

    def __init__(
        self,
        config,
        *,
        api,
        sources,
        lanes,
        preflight,
        trigger,
        now=None,
        deadline=None,
        policy=None,
        revision=None,
        app_id=None,
    ):
        if not all(callable(dep) for dep in (api, sources, lanes, preflight)):
            raise TypeError("injected dependencies must be callable")
        self._trigger = _validate_trigger(trigger)
        self._used = False
        super().__init__(
            config,
            api=_wrap_notification_api(api, self._trigger),
            sources=sources,
            lanes=lanes,
            preflight=preflight,
            now=now,
            deadline=deadline,
            policy=policy,
            revision=revision,
            app_id=app_id,
        )

    def prepare_one_shot(self, envelope):
        raise NotImplementedError("one-shot mode is not enabled on OfflineIntake")

    def run(self, environ):
        if type(environ) is not dict:
            raise TypeError("environ must be an explicit dict")
        _validate_trigger(self._trigger)
        with _BRIDGE_LOCK:
            if self._used:
                raise RuntimeError("OfflineIntake requires a fresh controller per invocation")
            self._used = True
            return super().run(dict(environ))

    def _select_hint_candidates(self, candidates):
        hint = self._trigger
        assert isinstance(hint, NotificationHint)
        store_binding = hint.store.binding
        if not isinstance(store_binding, rwi.RepositoryBinding) or store_binding != hint.binding:
            raise ValueError("trusted binding mismatch")

        obs = hint.store.get_observation(hint.pr_number, hint.base_sha, hint.head_sha)
        if not isinstance(obs, rwi.PairObservation):
            raise ValueError("missing observation")

        expected_central, expected_target = rwi.compute_pair_keys(
            hint.binding.full_name, hint.base_sha, hint.head_sha
        )
        if (
            obs.pr_number != hint.pr_number
            or obs.base_sha != hint.base_sha
            or obs.head_sha != hint.head_sha
            or obs.central_key != expected_central
            or obs.target_key != expected_target
        ):
            raise ValueError("observation identity mismatch")

        if (
            type(obs.receipt_count) is not int
            or obs.receipt_count < 1
            or not isinstance(obs.delivery_ids, tuple)
            or len(obs.delivery_ids) < 1
            or not all(type(item) is str and bool(item) for item in obs.delivery_ids)
            or obs.first_receipt_at is None
        ):
            raise ValueError("observation lacks real delivery")

        if (
            obs.has_conflicted_receipt
            or obs.poll_conflicted
            or obs.suppressed
            or obs.seen_central
            or obs.seen_target
            or obs.status not in _ALLOWED_STATUSES
        ):
            raise ValueError("observation is not eligible")

        repo = hub.object_api(self.api, "GET", f"/repos/{hint.binding.full_name}")
        eligible = eligible_repo(repo)
        repo_id = repo.get("id")
        if (
            eligible is None
            or eligible[0] != hint.binding.full_name
            or repo.get("full_name") != hint.binding.full_name
            or type(repo_id) is not int
            or repo_id != hint.binding.repository_id
        ):
            raise ValueError("current repository binding mismatch")

        matches = [
            item
            for item in candidates
            if isinstance(item, tuple)
            and len(item) == 5
            and item[1] == hint.binding.full_name
            and type(item[2]) is int
            and item[2] == hint.pr_number
            and item[3] == hint.base_sha
            and item[4] == hint.head_sha
        ]
        if len(matches) > 1:
            raise ValueError("ambiguous discovered candidates")
        return matches

    def _run_targets(
        self,
        candidates,
        since,
        binary,
        authorization=None,
        authorization_deadline=None,
    ):
        if authorization is not None or authorization_deadline is not None:
            raise ValueError("one-shot authorization is not supported")
        selected = (
            candidates
            if self._trigger is POLL
            else self._select_hint_candidates(candidates)
        )
        return super()._run_targets(selected, since, binary)
