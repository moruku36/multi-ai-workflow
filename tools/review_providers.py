"""Fixed reviewer contract: which provider and model executes each lane.

Trusted source only; no environment, PR or policy input can change it. A lane
never falls back to the other provider: that would silently undo the separation.
"""
from __future__ import annotations

import re

REVIEWERS = {
    "alibaba": {"provider": "xiaomi", "model": "mimo-v2.6-pro", "key": "MIMO_API_KEY"},
    "cloudflare": {"provider": "openai", "model": "gpt-6.1-terra", "key": "OPENAI_API_KEY"},
}
# A receipt records reviewers only. Builders are declared per PR, at the gate.
INDEPENDENCE = "NOT_VERIFIED_BUILDER_NOT_CHECKED"
# 'human' shares no provider with any reviewer. 'automation' is deliberately absent: it
# does not say which provider wrote the change, so it stays undeclared.
BUILDERS = frozenset(("anthropic", "google", "openai", "xiaomi", "human"))
BUILDER_LABEL = "builder:"


def model_matches(lane, name):
    """Exact configured model, or a dated snapshot of exactly that model."""
    model = REVIEWERS[lane]["model"]
    return type(name) is str and (name == model or (
        lane == "cloudflare"
        and re.fullmatch(re.escape(model) + r"-[0-9]{4}-[0-9]{2}-[0-9]{2}", name) is not None))


def reviewer(lane, observed):
    """Receipt fields for a completed lane, from the provider's reported model."""
    if not model_matches(lane, observed):
        raise ValueError("unexpected reviewer model")
    return {"reviewer_provider": REVIEWERS[lane]["provider"], "reviewer_model": observed}


def keys_present(environ):
    values = [environ.get(row["key"], "") for row in REVIEWERS.values()]
    return all(0 < len(v) <= 4096 and all(33 <= ord(c) <= 126 for c in v) for v in values)


def declared_builders(pr):
    """Providers declared for exactly this head, or None if undeclared or unclear.

    A label is 'builder:<provider>@<first 12 digits of the head SHA>'. Labels survive a
    push, so one for an earlier head says nothing about who built this one and is ignored.
    """
    labels, head = pr.get("labels"), (pr.get("head") or {}).get("sha")
    if (type(labels) is not list or type(head) is not str
            or not re.fullmatch(r"[0-9a-f]{40}", head)
            or not all(type(row) is dict and type(row.get("name")) is str for row in labels)):
        return None
    found = set()
    for name in (row["name"] for row in labels if row["name"].startswith(BUILDER_LABEL)):
        match = re.fullmatch(r"builder:([a-z]{1,20})@([0-9a-f]{12})", name)
        if match is None:
            return None
        if match[2] == head[:12]:
            found.add(match[1])
    return sorted(found) if found and found <= BUILDERS else None
