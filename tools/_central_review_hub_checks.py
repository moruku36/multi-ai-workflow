"""Write and verify GitHub Checks for the central review hub.

A write acknowledgment is never sufficient and a failed request is never retried.
"""
from __future__ import annotations

import json

if __package__:
    from ._central_review_hub_support import (
        Blocked, LEDGER, RECEIPT, json_bytes, object_api, pages, positive, require,
    )
else:
    from _central_review_hub_support import (
        Blocked, LEDGER, RECEIPT, json_bytes, object_api, pages, positive, require,
    )


class HttpFailure(Blocked):
    """Carries only a coarse numeric status; never body, header or URL."""

    def __init__(self, status):
        super().__init__()
        self.status = status


class CheckWriteFailure(Blocked):
    """Fixed-vocabulary check write/readback failure; no data-dependent text."""

    def __init__(self, kind, phase, category, status=None):
        super().__init__()
        self.detail = {"kind": kind, "phase": phase, "category": category}
        if type(status) is int and 100 <= status <= 599:
            self.detail["http_status"] = status


def checks(api, repository, head, name, maximum):
    return pages(api, f"/repos/{repository}/commits/{head}/check-runs?"
                 f"check_name={name}&filter=all", "check_runs", maximum)


def check_summary(report, maximum):
    body = json_bytes(report).decode("ascii")
    # All source-derived strings have gone through plain(); no fence breakers
    # or mentions survive. Raw source/provider bodies are never included.
    notice = ""
    if report.get("status") == "SOURCE_BLOCKED_OR_UNKNOWN":
        notice = ("\n\nManual review is required; see source_reason in the JSON receipt "
                  "below. The original diff is capped at 65536 bytes, and every request "
                  "must fit its lane's size, attempt and time limits.")
    summary = ("Partial source-only review; builder independence is not checked here. "
               "Untrusted finding previews require human resolution. No quality acceptance "
               "or merge authorization. Unknown outcomes consume reservations."
               + notice + "\n\n```json\n" + body + "\n```")
    require(len(summary.encode()) <= maximum)
    return {"title": "Central review receipt", "summary": summary}


def write_failure(kind, phase, error):
    if isinstance(error, HttpFailure):
        return CheckWriteFailure(kind, phase, "http_status", error.status)
    if isinstance(error, (Blocked, json.JSONDecodeError, UnicodeDecodeError)):
        return CheckWriteFailure(kind, phase, "invalid_response")
    return CheckWriteFailure(kind, phase, "unavailable")


def check_matches(saved, check_id, name, head, identity, status, conclusion, output):
    """Pure exact readback match; extra GitHub fields (including output) allowed."""
    if not isinstance(saved, dict):
        return False
    saved_output = saved.get("output")
    if not isinstance(saved_output, dict):
        return False
    return (type(saved.get("id")) is int and saved["id"] == check_id
            and saved.get("name") == name and saved.get("head_sha") == head
            and saved.get("external_id") == identity and saved.get("status") == status
            and "conclusion" in saved and saved["conclusion"] == conclusion
            and saved_output.get("title") == output.get("title")
            and saved_output.get("summary") == output.get("summary"))


def readback(api, kind, repository, check_id, name, head, identity, status,
             conclusion, output):
    # Exactly one GET by the already-known ID; never retried.
    try:
        saved, more = api("GET", f"/repos/{repository}/check-runs/{check_id}")
    except Exception as error:
        raise write_failure(kind, "readback_fetch", error) from None
    if more is not False or not check_matches(saved, check_id, name, head, identity,
                                              status, conclusion, output):
        raise CheckWriteFailure(kind, "readback_validate", "mismatch")


def create_check(api, repository, name, head, identity, output, **extra):
    kind = "ledger" if name == LEDGER else "receipt"
    payload = {"name": name, "head_sha": head, "external_id": identity,
               "status": "in_progress", "output": output, **extra}
    try:
        created = object_api(api, "POST", f"/repos/{repository}/check-runs", payload)
        check_id = positive(created.get("id"))
    except Exception as error:
        raise write_failure(kind, "post_ack", error) from None
    # Acknowledgment alone is insufficient: require durable readable state.
    readback(api, kind, repository, check_id, name, head, identity,
             payload["status"], payload.get("conclusion"), output)
    return check_id


def patch_receipt(api, repository, check_id, head, identity, payload):
    try:
        object_api(api, "PATCH", f"/repos/{repository}/check-runs/{check_id}", payload)
    except Exception as error:
        raise write_failure("receipt", "patch_ack", error) from None
    readback(api, "receipt", repository, check_id, RECEIPT, head, identity,
             payload["status"], payload.get("conclusion"), payload["output"])
