"""Serialized-payload and attempt budgets shared by both real review senders."""
from ocr_mimo_review import MAX_CALLS

MAX_REQUEST_BYTES = 65536
MAX_GUIDANCE_REQUEST_BYTES = 196608
MAX_CUMULATIVE_PAYLOAD_BYTES = 65536 * MAX_CALLS  # Existing eight-call envelope; no refunds.


class BudgetExceeded(ValueError):
    """Fixed-vocabulary budget stop; carries no request text."""

    def __init__(self, reason):
        super().__init__('serialized payload budget exhausted')
        self.reason = reason


class PayloadBudget:
    """Charge actual serialized provider bodies before forwarding; never refund."""

    def __init__(self, calls, *, request_bytes=MAX_REQUEST_BYTES,
                 cumulative_bytes=MAX_CUMULATIVE_PAYLOAD_BYTES):
        self.calls, self.attempts, self.bytes = calls, 0, 0
        self.request_bytes, self.cumulative_bytes = request_bytes, cumulative_bytes

    def reserve(self, body):
        if not isinstance(body, bytes) or not 0 < len(body) <= self.request_bytes:
            raise BudgetExceeded('payload_size')
        if self.attempts >= self.calls:
            raise BudgetExceeded('attempt_cap')
        if self.bytes + len(body) > self.cumulative_bytes:
            raise BudgetExceeded('cumulative_payload')
        self.attempts += 1
        self.bytes += len(body)


def effective_attempt_cap(cap, existing):
    if cap is None:
        return existing
    if type(cap) is not int or not 0 <= cap <= MAX_CALLS:
        raise ValueError('invalid attempt cap')
    return min(cap, existing)
