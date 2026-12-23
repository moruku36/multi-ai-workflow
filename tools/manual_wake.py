"""Synthetic manual recovery for a closed durable wake (stdlib only, offline).

A ManualWake is a DurableWake whose only extra capability is a single
operator-driven recovery step: an idle, closed owner holding a valid pinned
record may advance the closed generation by exactly one. It may do so only after
an independent synchronous verifier returns complete evidence tied to a fresh,
single-use request. Persistence alone never grants anything. Entry paths
(poll/receive) are inherited unchanged.
"""
from __future__ import annotations

import dataclasses
import uuid

import closed_record as a
import durable_wake as d
import review_webhook_ingress as i

__all__ = ("Operator", "Request", "Evidence", "FLAGS", "ManualWake")


class Operator:
    """Dedicated operator capability; matched by exact type and pinned instance."""

    __slots__ = ()

    def __init_subclass__(cls, **kw):
        raise TypeError("Operator is final")


@dataclasses.dataclass(frozen=True, eq=False, slots=True)
class Request:
    binding: i.RepositoryBinding
    identity: str
    generation: int
    challenge: object


@dataclasses.dataclass(frozen=True, eq=False, slots=True)
class Evidence:
    request: Request
    old_writer_retired: bool
    history_continuous: bool
    version_match: bool
    limit_match: bool
    healthy_writable: bool
    room: bool
    no_pending: bool
    central_reconciled: bool
    target_reconciled: bool
    reservations_reflected: bool


FLAGS = tuple(f.name for f in dataclasses.fields(Evidence) if f.name != "request")


def _canonical(ident):
    try:
        return type(ident) is str and str(uuid.UUID(ident)) == ident
    except (TypeError, ValueError, AttributeError):
        return False


def _record(rec):
    if type(rec) is not a.Record:
        return None
    if not _canonical(rec.identity):
        return None
    gen = rec.generation
    if type(gen) is not int or gen < 0:
        return None
    return rec


def _binding_ok(got, ref):
    if type(got) is not i.RepositoryBinding or type(ref) is not i.RepositoryBinding:
        return False
    for name in ("installation_id", "repository_id"):
        x, y = getattr(got, name), getattr(ref, name)
        if type(x) is not int or type(y) is not int or x <= 0 or x != y:
            return False
    x, y = got.full_name, ref.full_name
    return type(x) is str and type(y) is str and x == y


def _evidence_ok(ev, req):
    if type(ev) is not Evidence or ev.request is not req:
        return False
    return all(getattr(ev, name) is True for name in FLAGS)


class ManualWake(d.DurableWake):
    __slots__ = ("_m_op", "_m_verify", "_m_pin", "_m_challenge", "_m_dead")

    def __init__(self, p, b, config, environ, *, operator, verifier, **kw):
        if type(operator) is not Operator:
            raise TypeError("operator must be an Operator instance")
        if not callable(verifier):
            raise TypeError("verifier must be callable")
        self._m_op = operator
        self._m_verify = verifier
        self._m_pin = None
        self._m_challenge = None
        self._m_dead = False
        super().__init__(p, b, config, environ, **kw)
        try:
            pin = _record(a.inspect_record(self._p, self._b))
        except Exception:
            pin = None
        self._m_pin = pin  # pinned once; never adopted from another owner

    def _idle_closed(self):
        return (not self._busy and self.stopped and not self._m_dead
                and self._m_pin is not None)

    def request(self):
        """Fresh single-use request; supersedes any prior one. None unless idle closed."""
        self._m_challenge = None
        if not self._idle_closed():
            return None
        pin = self._m_pin
        challenge = object()
        req = Request(self._b, pin.identity, pin.generation, challenge)
        self._m_challenge = challenge
        return req

    def recover(self, operator, req):
        """Strict bool. Consumes the outstanding challenge on every attempt."""
        challenge = self._m_challenge
        self._m_challenge = None
        try:
            if not self._idle_closed() or challenge is None:
                return False
            pin = self._m_pin
            if type(operator) is not Operator or operator is not self._m_op:
                return False
            if type(req) is not Request or req.challenge is not challenge:
                return False
            if not _binding_ok(req.binding, self._b):
                return False
            if type(req.identity) is not str or req.identity != pin.identity:
                return False
            if type(req.generation) is not int or req.generation != pin.generation:
                return False
        except BaseException:
            return False
        self._busy = True
        try:
            return self._m_verified(pin, req) is True
        except BaseException:
            return False
        finally:
            self._busy = False

    def _m_verified(self, pin, req):
        cur = _record(a.inspect_record(self._p, self._b))
        if cur is None or cur.identity != pin.identity or cur.generation != pin.generation:
            return False
        evidence = self._m_verify(req)
        if not _evidence_ok(evidence, req):
            return False
        if not self.stopped or self._m_dead or self._m_pin is not pin:
            return False
        self._m_dead = True  # armed: any unconfirmed outcome permanently disables
        nxt = _record(a.advance(self._p, self._b, cur))
        if nxt is None or nxt.identity != pin.identity or nxt.generation != pin.generation + 1:
            return False
        self._m_pin = nxt
        self._m_dead = False
        self._lease = nxt
        return True
