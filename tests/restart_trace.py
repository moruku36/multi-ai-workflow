"""Restart v1: offline trace of a new owner on a retained store.

Serial synthetic fixture only; the caller binds and compares the output.
"""
import sys
import tempfile

import reconcile_trace as r

e = r.e
m = e.m
LABELS = ("HE", "PE")


class Restart:
    def __init__(self, tmp, label):
        self.label, self.run = label, r.Run(tmp, label)
        self.out, self.verified = [], []
        self.reflected = False
        self.op = m.Operator()
        self.identity = self.record().identity

    def record(self):
        return e.a.inspect_record(self.run.path, self.run.b)

    def verify(self, request):
        self.verified.append(request)
        return m.Evidence(request, *([True] * 9), self.reflected)

    def observe(self, code, closed, current=True):
        """Check one completion, then keep its status, generation and counts."""
        run, record = self.run, self.record()
        counts = [int(x) for x in code[1:]]
        e.need(len(counts) == 13, "code width")
        e.need(record.identity == self.identity, "record identity changed")
        e.need(0 <= record.generation <= 9, "generation width")
        e.need(run.owner.stopped is closed, "owner closed state")
        for start in (5, 9):
            n = counts[start]
            e.need(counts[start:start + 4] == [n, n, n, 2 * n],
                   "effects not proportional")
        if current:
            expected = [(p, stage) for p, n in (("A", counts[5]), ("B", counts[9]))
                        for _ in range(n) for stage in r.STAGES]
            e.need(run.events == expected, "effect order %r" % (run.events,))
        e.need(not run.errors and not run.faults, (run.errors, run.faults))
        kept = [record.generation, counts[3], counts[4], counts[5], counts[9]]
        self.out.append(code[0] + "".join(map(str, kept)))

    def overlap(self):
        run = self.run
        e.need(self.record().generation == 1, "initial generation")
        run.overlap(self.label[0], "B")
        e.need(len(run.codes) == 2 and run.sends == 1, "overlap completions")
        e.need(self.record().generation == 1, "generation moved in overlap")
        self.observe(run.codes[0], False, current=False)
        self.observe(run.codes[1], False)

    def call(self, kind, closed=False):
        run = self.run
        api, events, size = run.h.api.call_count, len(run.events), len(run.codes)
        (e.Run if closed else r.Run).call(run, kind)
        e.need(len(run.codes) == size + 1, "one completion per call")
        if closed:
            e.need(run.h.api.call_count == api, "API used while closed")
            e.need(len(run.events) == events, "effect while closed")
        self.observe(run.codes[-1], closed)

    def fail_ingest(self):
        run = self.run
        before = (run.receives, run.ingests)
        run.inject = True
        self.call("H", closed=True)
        e.need(not run.inject, "fault was not reached")
        e.need((run.receives, run.ingests) == (before[0] + 1, before[1] + 1),
               "fault delegation")

    def replace(self):
        run, old, entry = self.run, self.run.owner, self.run.entry
        e.need(old.stopped is True, "old owner not closed")
        run.candidates(True)
        run.owner = m.ManualWake(
            run.path, run.b, old._cfg, old._env, operator=self.op,
            verifier=self.verify, enabled=True, **old._deps)
        run.entry = e.event_entry.EventEntry(
            run.owner, e.w.w.FAKE_SECRET, enabled=True)
        e.need(run.owner is not old and run.entry is not entry, "not replaced")
        e.need(run.owner.stopped is True, "new owner did not start closed")

    def recover(self, request, closed):
        run = self.run
        events = len(run.events)
        result = run.owner.recover(self.op, request)
        e.need(type(result) is bool, "recovery result type")
        e.need(len(run.events) == events, "recovery had an effect")
        code = ("S" if result else "F") + "".join(map(str, run.counts()))
        self.observe(code, closed)

    def deliver_b(self):
        headers, raw = self.run.other
        event, delivery, signature = (value for _name, value in headers)
        self.run.sent = dict(event=event, delivery_id=delivery,
                             signature=signature, raw_body=raw,
                             secret=e.w.w.FAKE_SECRET)

    def scenario(self, negative):
        run = self.run
        self.overlap()                              # 1-2
        self.fail_ingest()                          # 3
        self.call("P", closed=True)                 # 4
        self.replace()
        self.call("H", closed=True)                 # 5
        first = run.owner.request()
        self.recover(first, closed=True)            # 6
        e.need(self.verified == [first], "first verification")
        self.reflected = True
        self.recover(first, closed=True)            # 7
        e.need(self.verified == [first], "spent request was verified again")
        self.call("P", closed=True)                 # 8
        if negative and self.label == "HE":
            self.out[-1] = self.out[-1].replace("T", "K", 1)
        e.need(run.owner.stopped is True, "owner opened without recovery")
        generation = self.record().generation
        second = run.owner.request()
        e.need(second is not first, "request not fresh")
        self.recover(second, closed=False)          # 9
        e.need(self.verified == [first, second], "second verification")
        e.need(self.record().generation == generation + 1, "generation step")
        self.call("P")                              # 10
        self.deliver_b()
        self.call("H")                              # 11
        self.call("H")                              # 12
        self.call("P")                              # 13
        e.need(len(self.out) == 13, "completion count")
        return " ".join([self.label] + self.out)


def trace(label, negative):
    with tempfile.TemporaryDirectory() as tmp:
        case = Restart(tmp, label)
        with e.spies(case.run):
            return case.scenario(negative)


def main(argv):
    if argv not in ([], ["neg"]):
        raise SystemExit("usage: restart_trace.py [neg]")
    lines = [trace(label, bool(argv)) for label in LABELS]
    sys.stdout.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
