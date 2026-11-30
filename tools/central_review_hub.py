#!/usr/bin/env python3
"""Bounded, disabled-by-default central coordinator; trusted hub code/config only.

Deployment requires a trusted hub checkout, a single non-cancelling concurrency
group, retained check runs, an installation GH_TOKEN and explicit runtime secrets.
This file is NOT activation, paid authorization or real-PR acceptance evidence.

Global reservations are append-only check runs on a fixed hub commit. EVERY
reservation, including failure/interruption/unknown, consumes its slot forever;
daily accounting includes every status. No refund, retry or automatic
reconciliation exists. A lost write response stops the entire run.

Git fetch is full (no lazy/promisor auth): all objects/history reachable from the
two validated commits can be downloaded. Time, captured output and OBSERVED disk
are bounded, but aggregate disk/wire bytes have no hard ceiling; a pack can grow
past the observed limit between polls. A runner disk quota is needed for a hard
ceiling. No target checkout, build, dependency, hook or config is executed.
auto.alibaba constructs its own bounded source-only scaffolding; control files
are rejected before it can materialize them. Its real relay/model are retained.

Offline seams: inject api (durable state/pagination), sources (immutable
extraction/rejections), lanes (sequential
outcomes), and preflight/now (activation/quota/staleness).
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import json
import os
import re
import sys
import time

# The trusted checkout must stay clean for controller_revision().
sys.dont_write_bytecode = True

from _central_review_hub_engine import (  # noqa: E402,F401 (re-exported API)
    CheckWriteFailure, GitHub, HttpFailure, Hub, check_summary, checks,
    create_check, validate_one_shot,
)
from _central_review_hub_support import (  # noqa: E402,F401 (re-exported API)
    ANCHOR, Blocked, HUB, LANES, LEDGER, LIMITS, OWNER, RECEIPT, REPO, ROOT,
    SafeGit, _lane_worker, current, discover, failed_lane_metadata,
    immutable_sources, json_bytes, lane_metadata, load_config, object_api,
    pages, plain, positive, preflight, real_lane, require, sha, stamp,
    strict_json, token, utc, validate_config,
)
from review_contracts import load_policy  # noqa: E402


def installation_id(environ):
    value = environ.get("INSTALLATION_ID", "")
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,15}", value) else None


def one_shot_text(environ):
    """The signed envelope from GitHub's event file, or "" for anything else.

    The runner prints a step's environment and a job condition's expanded inputs, so
    the envelope must appear in neither. Only an explicit one_shot dispatch is read.
    """
    if environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return ""
    with open(environ["GITHUB_EVENT_PATH"], "rb") as stream:
        raw = stream.read(262145)
    require(len(raw) <= 262144)
    inputs = strict_json(raw).get("inputs")
    if not isinstance(inputs, dict):
        return ""
    flag, text = inputs.get("one_shot"), inputs.get("one_shot_envelope")
    if flag is not True and flag != "true":
        # An envelope authorizes exactly one target. Never drop it and run the recurring
        # pass instead, which may review unrelated targets.
        require(text is None or text == "")
        return ""
    require(isinstance(text, str) and text)
    return text


def main():
    summary = {"status": "BLOCKED_OR_UNKNOWN", "reservations": 0,
               "completed": 0, "failed_or_unknown": 0}
    # Fixed vocabulary only: where a run stopped, never why or on which target.
    stage = "config"
    # No raw exception, provider body, source, finding or repository name may
    # reach the hub console, including a background HTTPServer traceback.
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            envelope_text = one_shot_text(os.environ)
            one_shot = bool(envelope_text)
            if not one_shot and os.environ.get("CENTRAL_REVIEW_ENABLED") != "true":
                summary["status"] = "DISABLED"  # No config/key/import/API work.
            else:
                config = load_config()
                if not one_shot and not config["enabled"]:
                    summary["status"] = "DISABLED"
                else:
                    limits = config["limits"]
                    policy, revision = load_policy(), None
                    deadline = time.monotonic() + limits["run_timeout_seconds"]
                    stage = "activation"
                    if one_shot:
                        require(len(envelope_text) <= 8192)
                        envelope = envelope_text.encode("ascii")
                    else:
                        utc(os.environ.get("CENTRAL_REVIEW_SINCE"))
                        require(config["paid_execution_authorized"])
                        from central_one_shot_auth import controller_revision
                        from central_one_shot_provenance import verify_launcher
                        stage = "controller_revision"
                        revision = controller_revision(deadline)
                        stage = "launcher_provenance"
                        verify_launcher(revision=revision, envelope=None, deadline=deadline)
                    stage = "controller_setup"
                    import automatic_dual_review as auto
                    api = GitHub(limits, deadline)
                    hub = Hub(config, api=api,
                              sources=lambda repo, base, head: immutable_sources(
                                  auto, limits, deadline, repo, base, head),
                              lanes=lambda lane, binary, diff, snapshots, attempt_cap=None, attempt_deadline=None: real_lane(
                                  auto, limits, deadline, lane, binary, diff, snapshots,
                                  attempt_cap, attempt_deadline),
                              preflight=lambda: preflight(auto), deadline=deadline,
                              policy=policy, revision=revision,
                              installation_id=installation_id(os.environ))
                    summary = hub.run_one_shot(envelope) if one_shot else hub.run()
    except Exception:
        summary["failed_or_unknown"] = 1
        summary["blocked_stage"] = stage
    print(json.dumps(summary, sort_keys=True))
    return int(summary["status"] == "BLOCKED_OR_UNKNOWN")


if __name__ == "__main__":
    raise SystemExit(main())
