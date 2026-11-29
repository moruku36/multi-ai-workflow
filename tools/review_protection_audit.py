"""Read-only audit of one default branch's effective ruleset protection.

Reading effective branch rules needs no administration permission, but bypass
actors stay invisible without it. They are reported as unknown, so this audit
alone never claims a verified protection. Design: global-review-design section 6.
"""
from __future__ import annotations

from _central_review_hub_support import positive, quote, require
from review_contracts import GATE

REQUIREMENTS = ("gate_required", "gate_source_pinned", "strict_up_to_date",
                "human_review_required", "stale_approvals_dismissed",
                "last_push_approval_required", "force_push_blocked", "deletion_blocked")
MAX_RULES = 100


def audit(rules, *, app_id):
    """Project documented rule shapes; anything malformed raises, never passes."""
    require(type(rules) is list and len(rules) < MAX_RULES)
    result = {name: False for name in REQUIREMENTS}
    for rule in rules:
        require(type(rule) is dict and type(rule.get("type")) is str)
        params = rule.get("parameters") or {}
        require(type(params) is dict)
        if rule["type"] == "required_status_checks":
            rows = params.get("required_status_checks")
            require(type(rows) is list and all(type(r) is dict for r in rows))
            gates = [r for r in rows if r.get("context") == GATE]
            if gates:
                result["gate_required"] = True
                result["gate_source_pinned"] |= all(
                    r.get("integration_id") == app_id for r in gates)
                result["strict_up_to_date"] |= (
                    params.get("strict_required_status_checks_policy") is True)
        elif rule["type"] == "pull_request":
            count = params.get("required_approving_review_count")
            result["human_review_required"] |= type(count) is int and count >= 1
            result["stale_approvals_dismissed"] |= (
                params.get("dismiss_stale_reviews_on_push") is True)
            result["last_push_approval_required"] |= (
                params.get("require_last_push_approval") is True)
        elif rule["type"] == "non_fast_forward":
            result["force_push_blocked"] = True
        elif rule["type"] == "deletion":
            result["deletion_blocked"] = True
    missing = [name for name in REQUIREMENTS if not result[name]]
    return {"requirements": result, "missing": missing, "bypass_actors": "unknown",
            "rules_complete": not missing,
            # Requires a separate operator readback of bypass actors.
            "protection_verified": False}


def read(api, full_name, branch, *, app_id):
    positive(app_id)
    data, more = api("GET", f"/repos/{full_name}/rules/branches/"
                     f"{quote(branch, safe='')}?per_page={MAX_RULES}&page=1")
    require(not more)
    return audit(data, app_id=app_id)
