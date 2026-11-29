#!/usr/bin/env python3
"""Unpaid central hub passes: 'observe' (read-only) and 'gate' (Checks write).

Neither pass holds a provider key, fetches source or runs target code. 'observe'
builds the coverage/protection ledger for the whole installation. 'gate' publishes
the latest-identity aggregate for explicitly enrolled repositories in shadow mode.
Only counts and public repositories reach the public Actions log.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import json
import os
import re
import sys
import time

# The trusted checkout must stay clean; also keeps runner state minimal.
sys.dont_write_bytecode = True

from _central_review_hub_engine import GitHub  # noqa: E402
from _central_review_hub_support import (  # noqa: E402
    HUB, OWNER, eligible_repo, load_config, open_pulls, pages, positive, require, sha, utc,
)
from review_contracts import enrolled, load_policy, pr_coverage  # noqa: E402
import review_inventory  # noqa: E402
import review_merge_gate  # noqa: E402
import review_protection_audit  # noqa: E402
from review_providers import REVIEWERS  # noqa: E402

MODES = {"observe": "CENTRAL_REVIEW_OBSERVE", "gate": "CENTRAL_REVIEW_GATE"}


def env_id(name):
    value = os.environ.get(name, "")
    require(re.fullmatch(r"[1-9][0-9]{0,15}", value))
    return int(value)


def bump(counts, key):
    counts[key] = counts.get(key, 0) + 1


def usable(api):
    """After an exhausted quota or run deadline, later reads mean nothing."""
    return time.monotonic() < api.deadline if hasattr(api, "deadline") else True


def observe(api, config, policy, *, app_id, installation_id, since):
    limits = config["limits"]
    repos = pages(api, "/installation/repositories?", "repositories",
                  limits["installation_repositories"])
    facts, pr_classes, pr_reasons, missing, attention = {}, {}, {}, {}, []
    unavailable = {"protection": 0, "pulls": 0}
    audited = complete_rules = 0
    for repo in repos:
        facts[repo["id"]] = {"installation_id": installation_id}
        eligible = eligible_repo(repo)
        if eligible is None:
            continue  # Still an inventory entry, with its exclusion reason.
        full_name, default = eligible
        rule = enrolled(policy, full_name)
        # Never follow a name onto a different (renamed/recreated) repository.
        match = rule is not None and rule["repository_id"] == repo["id"]
        if rule is not None and not match:
            facts[repo["id"]]["degraded"] = True
        row = {"full_name": full_name, "enrolled": match, "pull_requests": {},
               "protection_missing": None}
        try:
            result = review_protection_audit.read(api, full_name, default, app_id=app_id)
            audited += 1
            complete_rules += int(result["rules_complete"])
            row["protection_missing"] = result["missing"]
            for name in result["missing"]:
                bump(missing, name)
            facts[repo["id"]].update(configured=match,
                                     protection_verified=result["protection_verified"])
        except Exception:
            require(usable(api))
            unavailable["protection"] += 1  # Unknown, never an unprotected "pass".
        try:
            for pr in open_pulls(api, full_name, limits):
                kind, reason = pr_coverage(pr, full_name=full_name, default_branch=default,
                                           since=since)
                bump(pr_classes, kind)
                bump(pr_reasons, reason)
                bump(row["pull_requests"], reason)
        except Exception:
            require(usable(api))
            unavailable["pulls"] += 1
        if row["enrolled"] or row["pull_requests"]:
            attention.append(row)
    ids = {repo["id"] for repo in repos}
    inventory = review_inventory.build_inventory(
        repos, facts, owner=OWNER, hub=HUB, truncated=False, scope="installation",
        limit=limits["installation_repositories"])
    public = review_inventory.public_view(inventory)
    return {"complete": public["complete"] and not any(unavailable.values()),
            "owner_complete": public["owner_complete"],
            "incomplete_reasons": public["incomplete_reasons"],
            "inventory": public["summary"],
            "enrolled_missing_from_installation": sum(
                row["repository_id"] not in ids for row in policy["repositories"]),
            "pull_requests": {"by_class": dict(sorted(pr_classes.items())),
                              "by_reason": dict(sorted(pr_reasons.items()))},
            "protection": {"audited": audited, "rules_complete": complete_rules,
                           "missing": dict(sorted(missing.items())),
                           "bypass_actors": "unknown"},
            "unavailable": unavailable,
            # eligible_repo() admits only public repositories to this list.
            "attention": sorted(attention, key=lambda row: row["full_name"].lower())[:100]}


def gate(api, config, policy, *, app_id, installation_id, controller_sha, now):
    if policy["gate_mode"] != "shadow":
        return {"gate_mode": policy["gate_mode"], "repositories": 0, "states": {},
                "failed_or_unknown": 0}
    limits, states, failed, done = config["limits"], {}, 0, 0
    repos = {repo["id"]: repo for repo in pages(
        api, "/installation/repositories?", "repositories", limits["installation_repositories"])}
    for rule in policy["repositories"]:
        try:
            eligible = eligible_repo(repos[rule["repository_id"]])
            require(eligible is not None and eligible[0] == rule["full_name"])
            counts, _receipts = review_merge_gate.run_repository(
                api, rule, policy, limits=limits, default_branch=eligible[1], app_id=app_id,
                pulls=open_pulls(api, rule["full_name"], limits),
                installation_id=installation_id, controller_sha=controller_sha, now=now)
            for state, count in counts.items():
                states[state] = states.get(state, 0) + count
            done += 1
        except Exception:
            require(usable(api))
            failed += 1  # One unreadable repository must not hide the others.
    return {"gate_mode": "shadow", "repositories": done,
            "states": dict(sorted(states.items())), "failed_or_unknown": failed}


def main(argv):
    mode = argv[0] if len(argv) == 1 and argv[0] in MODES else None
    summary, code = {"mode": mode, "status": "BLOCKED_OR_UNKNOWN"}, 1
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            require(mode is not None)
            if os.environ.get(MODES[mode]) != "true":
                summary, code = {"mode": mode, "status": "DISABLED"}, 0
            else:
                require(os.environ.get("GITHUB_REPOSITORY") == HUB
                        and os.environ.get("GITHUB_REF") == "refs/heads/main"
                        and not any(os.environ.get(row["key"]) for row in REVIEWERS.values()))
                config, policy = load_config(), load_policy()
                api = GitHub(config["limits"],
                             time.monotonic() + config["limits"]["run_timeout_seconds"])
                app_id, installation = env_id("APP_ID"), env_id("INSTALLATION_ID")
                now = datetime.now(timezone.utc)
                if mode == "observe":
                    since = os.environ.get("CENTRAL_REVIEW_SINCE") or None
                    if since is not None:
                        utc(since)
                    result = observe(api, config, policy, app_id=positive(app_id),
                                     installation_id=installation, since=since)
                    failed = not result["complete"]
                else:
                    result = gate(api, config, policy, app_id=app_id,
                                  installation_id=installation, now=now,
                                  controller_sha=sha(os.environ.get("GITHUB_SHA")))
                    failed = bool(result["failed_or_unknown"])
                summary = {"mode": mode, "status": "INCOMPLETE" if failed else "COMPLETE",
                           **result}
                code = int(failed)
    except Exception:
        pass  # The fixed summary is the only public output of a failure.
    text = json.dumps(summary, sort_keys=True, indent=2)
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write("```json\n" + text + "\n```\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
