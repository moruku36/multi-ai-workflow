"""Reconcile v1: offline acceptance trace; the caller binds and compares it."""
import contextlib
import json
import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import event_entry_trace as e

c = e.w.c
LABELS = ("HE", "PE", "HD", "PD", "HZ", "PZ")
HEADS = dict(A=c.HEAD, B="c" * 40)
STAGES = ("central", "receipt", "source", "alibaba", "cloudflare")
METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")


class Run(e.Run):
    def __init__(self, tmp, label):
        self.stopped, self.draft = label[1] == "Z", label[1] == "D"
        self.events, self.faults = [], []
        self.listed, self.sends = set(), 0
        super().__init__(tmp, "Z" if self.stopped else "O")
        self.keys = {p: tuple(e.i.compute_pair_keys(c.TARGET, c.BASE, head))
                     for p, head in HEADS.items()}
        self.ids = {key: (p, stage) for p, keys in self.keys.items()
                    for key, stage in zip(keys, STAGES)}
        e.need(len(self.ids) == 4, "pair keys not distinct")
        raw = e.w.w._make_payload(self.b, pr_number=2, action="opened",
                                  base_sha=c.BASE, head_sha=HEADS["B"])
        e.need(json.loads(raw)["pull_request"].get("draft") is not True, "B draft")
        delivery = str(uuid.uuid4())
        e.need(delivery != self.sent["delivery_id"] and raw != self.sent["raw_body"],
               "B not distinct")
        self.other = ((("X-GitHub-Event", self.sent["event"]),
                       ("X-GitHub-Delivery", delivery),
                       ("X-Hub-Signature-256", e.w.w._sign(raw, e.w.w.FAKE_SECRET))),
                      raw)
        self.rows = dict(A=(self.sent["delivery_id"], 1, c.BASE, HEADS["A"]),
                         B=(delivery, 2, c.BASE, HEADS["B"]))
        self.candidates(False)
        self.real_api = self.h.api.side_effect
        self.real_source = self.h.sources.side_effect
        self.real_lane = self.h.lanes.side_effect
        self.h.api.side_effect = self.api
        self.h.sources.side_effect = self.source
        self.h.lanes.side_effect = self.lane
        self.baseline = self.h.api.call_count

    def note(self, condition, message):
        """Record a fault without stopping the scenario; verify() raises it."""
        if not condition:
            self.faults.append(message)

    def candidates(self, include):
        pulls = [c.pull()]
        if include:
            pulls.append(c.pull(2, HEADS["B"], draft=self.draft))
        self.h.memory.pulls[c.TARGET] = pulls

    def api(self, *args, **kw):
        values = args + tuple(kw.values())
        texts = [x for x in values if isinstance(x, str)]
        method = next((x for x in texts if x in METHODS), "?")
        path = next((x for x in texts if x.startswith("/repos/")), "")
        if method == "POST":
            body = next((x for x in values
                         if isinstance(x, dict) and "external_id" in x), {})
            key = self.ids.get(body.get("external_id"))
            target = path == "/repos/%s/check-runs" % c.TARGET
            self.note(key is not None and path.endswith("/check-runs")
                      and target == (key[1] == "receipt"), "unexpected POST " + path)
            self.events.append(key or ("?", "post"))
        else:
            self.note(method == "GET" or
                      (method == "PATCH" and "/check-runs/" in path),
                      "unexpected API call " + method + " " + path)
        result = self.real_api(*args, **kw)
        if method == "GET" and path.startswith("/repos/%s/pulls?" % c.TARGET):
            self.listed.update(row.get("number") for row in result[0])
        return result

    def source(self, *args, **kw):
        pair = next((p for p, head in HEADS.items()
                     if args == (c.TARGET, c.BASE, head)), "?")
        self.note(pair != "?" and not kw, "unexpected source arguments")
        self.events.append((pair, "source"))
        return self.real_source(*args, **kw)

    def lane(self, *args, **kw):
        receipts = self.h.receipts()
        key = self.ids.get(receipts[-1]["external_id"]) if receipts else None
        pair = key[0] if key and key[1] == "receipt" else "?"
        name = args[0] if args else "?"
        self.note(pair != "?" and name in STAGES[3:] and not kw, "unexpected lane")
        self.events.append((pair, name))
        return self.real_lane(*args, **kw)

    def counts(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT delivery_id,pr_number,base_sha,head_sha "
                              "FROM deliveries").fetchall()
        central = [row["external_id"] for row in self.h.ledger()]
        receipts = [row["external_id"] for row in self.h.receipts()]
        sources = [x.args for x in self.h.sources.call_args_list]
        lanes = [p for p, stage in self.events if stage not in STAGES[:3] + ("post",)]
        self.note(set(rows) <= set(self.rows.values()), "unknown delivery row")
        self.note(set(central) <= {k[0] for k in self.keys.values()},
                  "unknown central key")
        self.note(set(receipts) <= {k[1] for k in self.keys.values()},
                  "unknown receipt key")
        self.note(len(lanes) == self.h.lanes.call_count, "lane witness")
        result = [self.receives, self.polls, self.ingests,
                  rows.count(self.rows["A"]), rows.count(self.rows["B"])]
        for p, head in HEADS.items():
            result += [central.count(self.keys[p][0]), receipts.count(self.keys[p][1]),
                       sources.count((c.TARGET, c.BASE, head)), lanes.count(p)]
        e.need(all(0 <= n <= 9 for n in result), "counter width")
        return result

    def call(self, kind):
        if kind == "B":
            e.need(self.entered.is_set() and not self.release.is_set(),
                   "B must contend while first is held")
            before = (self.h.api.call_count, self.counts(), len(self.events))
            self.sends += 1
            status = self.entry.webhook("POST", *self.other)
            counts = self.counts()
            self.note(before == (self.h.api.call_count, counts, len(self.events)),
                      "B had an effect")
            self.note(not self.release.is_set() and not self.codes,
                      "B did not complete before first")
            self.codes.append(e.LETTERS[status] + "".join(map(str, counts)))
            return
        if kind == "P":
            self.listed.clear()
        super().call(kind)
        if kind == "P" and not self.stopped:
            current = {row["number"] for row in self.h.memory.pulls[c.TARGET]}
            self.note(self.listed == current, "poll did not GET the current list")

    def verify(self):
        self.note(self.sends == 1 and len(self.codes) == 4, "call count")
        if self.stopped:
            self.note(self.h.api.call_count == self.baseline, "API used while stopped")
        seen = list(dict.fromkeys(p for p, _stage in self.events))
        self.note(seen == ["A", "B"][:len(seen)], "pair order")
        self.note(self.events == [(p, s) for p in seen for s in STAGES],
                  "effect order %r" % (self.events,))
        e.need(not self.errors and not self.faults, (self.errors, self.faults))


def scenario(label, neg):
    with tempfile.TemporaryDirectory() as tmp:
        run = Run(tmp, label)
        with e.spies(run):
            run.overlap(label[0], "B")
            run.candidates(not (neg and label == "HE"))
            run.call("P")
            run.candidates(True)
            run.call("P")
        print(" ".join([label] + run.codes), flush=True)
        run.verify()


def main(argv):
    e.need(argv in ([], ["neg"]), "usage: reconcile_trace.py [neg]")
    for label in LABELS:
        scenario(label, argv == ["neg"])


if __name__ == "__main__":
    main(sys.argv[1:])
