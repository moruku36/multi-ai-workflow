"""Who may spend, on what, and how often: checks before any paid review call.

Every check fails closed. Nothing here reads policy, labels or text from a PR.
"""
from __future__ import annotations

from datetime import timedelta
import re

MAX_RESERVATIONS_PER_UTC_DAY = 6  # Same bound as the central hub.
RECEIPT = 'dual-review-receipt'
WORKFLOW = 'automatic-dual-review.yml'
SHA = re.compile(r'[0-9a-f]{40}\Z')
STARTED = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def require_first_attempt(environ):
    """A rerun keeps its old creation date, so the daily count could not see it."""
    require(environ.get('GITHUB_RUN_ATTEMPT') == '1', 'reruns never spend; push or reopen')


def require_eligible(pr, repository, base, head):
    """Same-repository heads only: pushing one already requires write access."""
    require(type(pr) is dict and pr.get('state') == 'open', 'pull request is not open')
    ours, theirs = pr['base']['repo'], pr['head'].get('repo')
    require(pr['base']['ref'] == 'main' and ours['full_name'] == repository
            and type(theirs) is dict and theirs.get('full_name') == repository
            and type(ours.get('id')) is int and theirs.get('id') == ours['id'],
            'only same-repository pull requests may spend')
    require(pr['base']['sha'] == base and pr['head']['sha'] == head, 'pull request moved')


def reject_control_paths(paths):
    """The pinned CLI loads project rules; never materialize target-controlled config."""
    for path in paths:
        for part in path.casefold().split('/'):
            require(not (part.startswith('.') or 'opencodereview' in part
                         or part in ('config.json', 'rule.json')), 'control path unsupported')


def complete_rows(page, key):
    """One page that proves it is the whole listing, or nothing."""
    rows = page.get(key) if type(page) is dict else None
    require(type(rows) is list and type(page.get('total_count')) is int
            and len(rows) == page['total_count'] <= 100, 'incomplete GitHub listing')
    return rows


def receipts(api, repository, head):
    return complete_rows(api('GET', f'/repos/{repository}/commits/{head}/check-runs'
                             f'?check_name={RECEIPT}&filter=all&per_page=100'), 'check_runs')


def require_daily_budget(api, repository, now):
    """Count today's reservations from GitHub's own runs and Checks, then compare.

    The workflow's concurrency group serializes runs. Yesterday's runs are included
    because one may have been queued across midnight.
    """
    since = (now - timedelta(days=1)).strftime('%Y-%m-%d')
    today = now.strftime('%Y-%m-%d')
    runs = complete_rows(api('GET', f'/repos/{repository}/actions/workflows/{WORKFLOW}/runs'
                             f'?created=%3E%3D{since}&per_page=100'), 'workflow_runs')
    heads = {run['head_sha'] for run in runs if run.get('conclusion') != 'skipped'}
    require(all(type(sha) is str and SHA.match(sha) for sha in heads), 'invalid run head')
    used = 0
    for head in sorted(heads):
        for row in receipts(api, repository, head):
            started = row.get('started_at')
            require(type(started) is str and STARTED.match(started), 'invalid receipt time')
            used += started[:10] >= today
    require(used < MAX_RESERVATIONS_PER_UTC_DAY, 'daily reservation budget exhausted')


def require_readback(row, identity, head, check_id):
    require(type(row) is dict and row.get('id') == check_id and row.get('name') == RECEIPT
            and row.get('head_sha') == head and row.get('external_id') == identity
            and row.get('status') == 'in_progress'
            and (row.get('app') or {}).get('slug') == 'github-actions',
            'reservation readback differs; do not spend')
