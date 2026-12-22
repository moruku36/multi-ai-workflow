import sys
import tempfile
import unittest.mock

import check_review_wake as w

A = w.c.BASE
B = w.c.HEAD
C = "c" * 40
D = "d" * 40
ZERO = (0, 0, 0, 0)
FULL = (1, 1, 1, 2)
MODES = ("ignore", "deny", "unknown")
TABLE = {
    ("complete", False, ZERO): 0,
    ("complete", False, FULL): 1,
    ("stopped", True, ZERO): 2,
    ("recorded", False, ZERO): 3,
}


class Fail(Exception):
    pass


def check(cond, msg):
    if not cond:
        raise Fail(msg)


def norm(value):
    if isinstance(value, str):
        return value
    inner = getattr(value, "value", None)
    if isinstance(inner, str):
        return inner
    return repr(value)


def effects(h):
    return (len(h.ledger()), len(h.receipts()), h.sources.call_count, h.lanes.call_count)


def measure(h, action):
    before = effects(h)
    result = action()
    after = effects(h)
    return result, tuple(x - y for x, y in zip(after, before))


def digit(status, stopped, delta):
    check(type(stopped) is bool, "stopped flag %r" % (stopped,))
    key = (norm(status), stopped, delta)
    check(key in TABLE, "unclassified outcome %r" % (key,))
    return TABLE[key]


def seed(s, b, pr, gen, disp, base, head, central, target):
    return s.record_poll(
        binding=b,
        pr_number=pr,
        snapshot_generation=gen,
        disposition=disp,
        base_sha=base,
        head_sha=head,
        central_seen=central,
        target_seen=target,
    )


def external_id(receipt):
    if isinstance(receipt, dict):
        return receipt.get("external_id")
    return getattr(receipt, "external_id", None)


def start(patcher):
    patcher.start()
    return patcher.stop


def patch_consumed(**kwargs):
    return start(unittest.mock.patch.object(w.rw, "_consumed", **kwargs))


def followup(h, b, k, status, got):
    if got == 1:
        receipts = h.receipts()
        check(len(receipts) >= 1 and external_id(receipts[-1]) == A + ":" + B, "receipt external_id")
    if got == 2:
        again, delta = measure(h, k.poll)
        check(norm(again) == "stopped" and k.stopped is True and delta == ZERO, "sticky poll stop")
        reply, delta = measure(h, lambda: k.receive(w._event(b, "opened")))
        check(norm(reply) == "stopped" and k.stopped is True and delta == ZERO, "sticky receive stop")
    else:
        again, delta = measure(h, k.poll)
        check(norm(again) == norm(status) and k.stopped is False and delta == ZERO, "repeat poll")


def run_case(expect, setup=None, fault=None, mutated=False):
    with tempfile.TemporaryDirectory() as tmp:
        h, b, s, k = w._setup(tmp, True)
        if setup is not None:
            setup(h, b, s, k)
        undo = fault(h, b, s, k) if fault is not None else None
        try:
            status, delta = measure(h, k.poll)
            stopped = k.stopped
        finally:
            if undo is not None:
                undo()
        got = digit(status, stopped, delta)
        if not mutated:
            check(got == expect, "expected %d got %d" % (expect, got))
            followup(h, b, k, status, got)
        return got


def f1(central, target):
    def setup(h, b, s, k):
        seed(s, b, 1, 1, "draft", A, B, False, False)
        k.fresh = lambda binding, p, a, head, g, did: (binding, p, g, a, head, "eligible", central, target)
        result, delta = measure(h, lambda: k.receive(w._event(b, "ready_for_review")))
        check(norm(result) == "deferred", "F1 receive not deferred: %r" % (result,))
        check(delta == ZERO and k.stopped is False, "F1 receive effects")
        observation = s.get_observation(1, A, B)
        check(observation is not None and observation.suppressed is True, "F1 suppression")

    return setup


def g1_4(h, b, s, k):
    seed(s, b, 2, 1, "eligible", A, B, False, True)
    check(s.get_observation(1, A, B) is None, "g1.4 observation")


def g1_5(h, b, s, k):
    seed(s, b, 1, 1, "eligible", A, B, True, False)
    seed(s, b, 1, 2, "eligible", A, C, False, False)
    check(s.get_observation(1, A, B) is None, "g1.5 observation")


def g1_6(h, b, s, k):
    seed(s, b, 1, 2, "eligible", A, C, False, False)
    result = seed(s, b, 1, 1, "eligible", A, B, False, True)
    check("ignored_stale" in repr(result), "g1.6 not ignored_stale: %r" % (result,))
    check(s.get_observation(1, A, B) is None, "g1.6 observation")


def g1_7(h, b, s, k):
    seed(s, b, 1, 1, "eligible", A, B, True, True)
    seed(s, b, 1, 2, "eligible", A, B, False, False)


def g2_2(h, b, s, k):
    seed(s, b, 1, 1, "eligible", A, C, True, False)


def g2_3(h, b, s, k):
    seed(s, b, 1, 1, "eligible", D, B, False, True)


def g2_4(h, b, s, k):
    seed(s, b, 2, 1, "eligible", A, C, True, False)
    h.memory.pulls[w.c.TARGET].append(w.c.pull(2, C))


def g2_5(h, b, s, k):
    h.memory.pulls[w.c.TARGET][0]["draft"] = True


def g2_6(h, b, s, k):
    k.enabled = False


def g2_7(h, b, s, k):
    status, delta = measure(h, k.poll)
    check(digit(status, k.stopped, delta) == 1, "g2.7 first poll")
    check(external_id(h.receipts()[-1]) == A + ":" + B, "g2.7 receipt external_id")


def add_pr2(h, b, s, k):
    h.memory.pulls[w.c.TARGET].append(w.c.pull(2, C))


def read_tx_fault(h, b, s, k):
    return start(unittest.mock.patch.object(s, "_read_tx", side_effect=RuntimeError()))


def verify_fault(h, b, s, k):
    return start(unittest.mock.patch.object(s, "_verify_binding", side_effect=RuntimeError()))


def late_fault(h, b, s, k):
    return patch_consumed(side_effect=[False, RuntimeError()])


def repo_fault(h, b, s, k):
    h.memory.repositories[0]["id"] = 99

    def undo():
        h.memory.repositories[0]["id"] = 1

    return undo


def main(argv):
    if len(argv) > 2 or (len(argv) == 2 and argv[1] not in MODES):
        raise Fail("usage: poll_trace.py [ignore|deny|unknown]")
    mode = argv[1] if len(argv) == 2 else None

    ignore = mode == "ignore"
    ignore_fault = (lambda h, b, s, k: patch_consumed(return_value=False)) if ignore else None
    group1 = [f1(True, False), f1(False, True), f1(True, True), g1_4, g1_5, g1_6, g1_7]
    line1 = "".join(str(run_case(0, setup, ignore_fault, ignore)) for setup in group1)

    deny = mode == "deny"
    deny_fault = lambda h, b, s, k: patch_consumed(return_value=True)
    group2 = [(1, None), (1, g2_2), (1, g2_3), (1, g2_4), (0, g2_5), (3, g2_6), (0, g2_7)]
    digits2 = []
    for index, (expect, setup) in enumerate(group2):
        mutated = deny and index < 4
        digits2.append(str(run_case(expect, setup, deny_fault if mutated else None, mutated)))
    line2 = "".join(digits2)

    unknown = mode == "unknown"
    unknown_value = False if unknown else None
    unknown_fault = lambda h, b, s, k: patch_consumed(return_value=unknown_value)
    group3 = [
        (None, read_tx_fault, False),
        (None, verify_fault, False),
        (None, unknown_fault, unknown),
        (add_pr2, late_fault, False),
        (None, repo_fault, False),
    ]
    line3 = "".join(str(run_case(2, setup, fault, mutated)) for setup, fault, mutated in group3)

    sys.stdout.write(line1 + "\n" + line2 + "\n" + line3 + "\n")
    return 0


if __name__ == "__main__":
    try:
        code = main(sys.argv)
    except Fail as exc:
        sys.stderr.write("FAIL: %s\n" % exc)
        code = 1
    sys.exit(code)
