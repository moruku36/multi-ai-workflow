"""Offline v1 pull-request event entry (no listener, network or real secret).

One trusted local owner, one EventEntry per ManualWake. All traffic must pass
through the same instance; recovery is external and happens only in quiescence.
Returned values are local statuses, not HTTP acknowledgements or review claims.
"""
import string
import threading

from manual_wake import ManualWake

_MAX_BODY = 1048576
_TOKEN = frozenset(string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~")
_CRITICAL = {
    "x-github-event": "event",
    "x-github-delivery": "delivery_id",
    "x-hub-signature-256": "signature",
}


def _fields(method, headers, body):
    """Return the critical header values, or None for a malformed transport."""
    if type(method) is not str or method != "POST":
        return None
    if type(body) is not bytes or not 1 <= len(body) <= _MAX_BODY:
        return None
    if type(headers) is not tuple or not 1 <= len(headers) <= 64:
        return None
    found = {}
    for pair in headers:
        if type(pair) is not tuple or len(pair) != 2:
            return None
        name, value = pair
        if type(name) is not str or type(value) is not str:
            return None
        if not 1 <= len(name) <= 128 or not _TOKEN.issuperset(name):
            return None
        if not 1 <= len(value) <= 1024 or not all(" " <= ch <= "~" for ch in value):
            return None
        key = _CRITICAL.get(name.lower())
        if key is None:
            continue
        if key in found:
            return None
        found[key] = value
    if len(found) != len(_CRITICAL) or found["event"] != "pull_request":
        return None
    return found


class EventEntry:
    """Nonblocking single-entry gate in front of exactly one ManualWake."""
    __slots__ = ("_owner", "_secret", "_enabled", "_lock")

    def __init__(self, owner, secret, *, enabled=False):
        if type(owner) is not ManualWake:
            raise TypeError("owner must be an exact ManualWake")
        if type(secret) is not bytes or len(secret) < 16:
            raise ValueError("secret must be at least 16 exact bytes")
        self._owner = owner
        self._secret = secret
        self._enabled = enabled is True
        self._lock = threading.Lock()

    def webhook(self, method, headers, body):
        if not self._enabled:
            return "disabled"
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            found = _fields(method, headers, body)
            if found is None:
                return "rejected"
            return self._owner.receive(dict(
                event=found["event"], delivery_id=found["delivery_id"],
                signature=found["signature"], raw_body=body, secret=self._secret))
        finally:
            self._lock.release()

    def poll(self):
        if not self._enabled:
            return "disabled"
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            return self._owner.poll()
        finally:
            self._lock.release()
