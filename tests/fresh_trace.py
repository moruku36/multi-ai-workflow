import check_review_wake as w
import tempfile

SCENARIOS = (
    ("draft", "ready_for_review", w.c.HEAD),
    ("closed", "reopened", w.c.HEAD),
    ("eligible", "synchronize", "c" * 40),
)
MODES = ("ok", "draft", "closed", "other", "central", "target", "unknown", "race", "lost")
DIGITS = {("complete", False): "1", ("deferred", False): "0", ("stopped", True): "2"}
ZERO = (0, 0, 0, 0)
ONE = (1, 1, 1, 2)
GENERATIONS = {"unknown": 1, "lost": 1, "race": 3}


def _req(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _effects(h):
    return (len(h.ledger()), len(h.receipts()), h.sources.call_count, h.lanes.call_count)


def _stopped(k):
    for name in ("stopped", "_stopped"):
        if hasattr(k, name):
            v = getattr(k, name)
            _req(type(v) is bool, "stop flag is not bool")
            return v
    raise AssertionError("wake exposes no stop flag")


def _case(prior, action, head, mode):
    with tempfile.TemporaryDirectory() as tmp:
        h, b, s, k = w._setup(tmp, True)
        s.record_poll(
            binding=b,
            pr_number=1,
            snapshot_generation=1,
            disposition=prior,
            base_sha=w.c.BASE,
            head_sha=head,
            central_seen=False,
            target_seen=False,
        )
        e = w._event(b, action)
        calls = []
        errors = []

        def fresh(binding, pr_number, base_sha, head_sha, generation, delivery_id):
            calls.append((pr_number, base_sha, head_sha, generation, delivery_id))
            try:
                _req(binding is b or binding == b, "binding arg")
                _req(type(pr_number) is int and pr_number == 1, "pr arg")
                _req(base_sha == w.c.BASE, "base arg")
                _req(head_sha == w.c.HEAD, "head arg")
                _req(type(generation) is int and generation == 2, "generation arg")
                _req(delivery_id == e["delivery_id"], "delivery arg")
                o = s.get_observation(1, w.c.BASE, w.c.HEAD)
                _req(o is not None, "observation missing in callback")
                _req(e["delivery_id"] in o.delivery_ids, "delivery not recorded before callback")
            except Exception as exc:
                errors.append(repr(exc))
                raise
            if mode == "lost":
                raise RuntimeError("synthetic adapter lost")
            if mode == "race":
                s.record_poll(
                    binding=b,
                    pr_number=1,
                    snapshot_generation=3,
                    disposition="draft",
                    base_sha=w.c.BASE,
                    head_sha=w.c.HEAD,
                    central_seen=False,
                    target_seen=False,
                )
            disposition = mode if mode in ("draft", "closed") else "eligible"
            current_head = "d" * 40 if mode == "other" else w.c.HEAD
            central = None if mode == "unknown" else mode == "central"
            target = mode == "target"
            return (binding, pr_number, generation, w.c.BASE, current_head, disposition, central, target)

        k.fresh = fresh
        status = k.receive(e)
        _req(not errors, "callback assertion failed: " + "; ".join(errors))
        stopped = _stopped(k)
        _req((status, stopped) in DIGITS, "unexpected outcome %r" % ((status, stopped),))
        digit = DIGITS[(status, stopped)]
        _req(len(calls) == 1, "callback count %d" % len(calls))
        expected = ONE if digit == "1" else ZERO
        _req(_effects(h) == expected, "effects %r" % (_effects(h),))

        latest = s.get_latest_poll(1)
        _req(latest is not None, "latest poll missing")
        _req(latest.snapshot_generation == GENERATIONS.get(mode, 2), "poll generation %r" % latest.snapshot_generation)
        if mode in ("central", "target"):
            o = s.get_observation(1, w.c.BASE, w.c.HEAD)
            _req(o is not None and o.suppressed is True, "suppressed not set")

        if digit == "1":
            dup = k.receive(e)
            _req(dup != "stopped" and not _stopped(k), "duplicate stopped")
            _req(_effects(h) == ONE, "duplicate produced effects")
            polled = k.poll()
            _req(polled == "complete", "poll status %r" % (polled,))
            _req(not _stopped(k), "poll stopped")
            _req(_effects(h) == ONE, "poll produced effects")
        elif digit == "2":
            polled = k.poll()
            _req(polled == "stopped", "poll after stop %r" % (polled,))
            again = k.receive(e)
            _req(again == "stopped", "receive after stop %r" % (again,))
            _req(_stopped(k), "stop not sticky")
            _req(_effects(h) == ZERO, "effects after stop")

        _req(len(calls) == 1, "callback count after follow-up %d" % len(calls))
        _req(not errors, "callback assertion failed late")
        return digit


def main():
    out = []
    for prior, action, head in SCENARIOS:
        for mode in MODES:
            out.append(_case(prior, action, head, mode))
    _req(len(out) == 27 and all(d in "012" for d in out), "trace shape")
    print("".join(out))


if __name__ == "__main__":
    main()
