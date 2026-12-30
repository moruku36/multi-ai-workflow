"""Who may spend, on what, and how often: checks before any paid review call.

Every check fails closed. Nothing here reads policy, labels or text from a PR.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from enum import Enum

MAX_RESERVATIONS_PER_UTC_DAY = 30  # Owner decision, 2026-11-30. The central hub keeps its own.
DAY_MARGIN = timedelta(minutes=15)  # The job is cancelled after 10.
RECEIPT = 'dual-review-receipt'
LEDGER = 'dual-review-budget-'
LEDGER_COMMIT = 'f715e63bc2a76a02984c171d87d0b3bc94931676'  # On main; never changes.
RESERVATION_STAGES = ('receipt_lookup', 'receipt_create', 'receipt_readback',
                      'ledger_create', 'ledger_readback')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


class ReservationFailed(ValueError):
    """A reservation stopped at a fixed stage. It may still have persisted; never replay it."""

    def __init__(self, stage):
        require(stage in RESERVATION_STAGES, 'unknown reservation stage')
        super().__init__('reservation failed or outcome unknown; reconcile before retry')
        self.stage = stage


@contextmanager
def reservation_step(stage):
    """Replace any failure with its fixed stage and message; never reuse the original text."""
    try:
        yield
    except Exception:
        raise ReservationFailed(stage) from None


def require_first_attempt(environ):
    """A rerun replays an old event; the PR it describes may have changed since."""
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


class SourceReason(Enum):
    SNAPSHOT_LIMIT = "snapshot_limit"
    DIFF_LIMIT = "diff_limit"
    PATH_LIMIT = "path_limit"
    CONTROL_PATH = "control_path"
    UNSUPPORTED_BLOB = "unsupported_blob"


_SOURCE_REASON_CODES = {
    SourceReason.SNAPSHOT_LIMIT: "snapshot_limit",
    SourceReason.DIFF_LIMIT: "diff_limit",
    SourceReason.PATH_LIMIT: "path_limit",
    SourceReason.CONTROL_PATH: "control_path",
    SourceReason.UNSUPPORTED_BLOB: "unsupported_blob",
}


class SourceRejected(ValueError):
    """Typed source admission rejection carrying a fixed SourceReason."""

    def __init__(self, reason, message):
        if type(reason) is not SourceReason:
            raise TypeError("SourceReason member required")
        super().__init__(message)
        self.reason = reason


def source_reason(exc):
    """Return a fixed source_reason code only for an exact typed rejection."""
    if type(exc) is SourceRejected:
        reason = getattr(exc, "reason", None)
        if type(reason) is SourceReason:
            return _SOURCE_REASON_CODES.get(reason, "unknown")
    return "unknown"


def reject_control_paths(paths):
    """The pinned CLI loads project rules; never materialize target-controlled config."""
    for path in paths:
        for part in path.casefold().split('/'):
            if (part.startswith('.') or 'opencodereview' in part
                    or part in ('config.json', 'rule.json')):
                raise SourceRejected(
                    SourceReason.CONTROL_PATH,
                    'control path unsupported')


def complete_rows(page, key):
    """One page that proves it is the whole listing, or nothing."""
    rows = page.get(key) if type(page) is dict else None
    require(type(rows) is list and type(page.get('total_count')) is int
            and len(rows) == page['total_count'] <= 100, 'incomplete GitHub listing')
    return rows


def require_day(now):
    """Today, if the whole job must end before the next UTC day's budget begins."""
    day = now.strftime('%Y-%m-%d')
    require((now + DAY_MARGIN).strftime('%Y-%m-%d') == day, 'too close to the next UTC day')
    return day


def require_same_day(now, day):
    require(now.strftime('%Y-%m-%d') == day, 'reservation belongs to another UTC day')


def named_checks(api, repository, commit, name):
    """Every Check of that name on the commit, or an error.

    GitHub lists Checks from a reference's newest 1,000 suites only, so a commit
    with more could hide an older marker.
    """
    suites = api('GET', f'/repos/{repository}/commits/{commit}/check-suites?per_page=1')
    count = suites.get('total_count') if type(suites) is dict else None
    require(type(count) is int and 0 <= count < 1000, 'Check history may be incomplete')
    return complete_rows(api('GET', f'/repos/{repository}/commits/{commit}/check-runs'
                             f'?check_name={name}&filter=all&per_page=100'), 'check_runs')


def receipts(api, repository, head):
    return named_checks(api, repository, head, RECEIPT)


def require_base_tip(api, repository, base):
    ref = api('GET', f'/repos/{repository}/git/ref/heads/main')
    require(type(ref) is dict and ref.get('ref') == 'refs/heads/main'
            and (ref.get('object') or {}).get('sha') == base, 'pull request is behind main')


def slots(api, repository, day):
    """The day's ledger: one Check per reservation on a fixed commit of main.

    It does not depend on PR branches or on the runs that made the reservations.
    """
    return named_checks(api, repository, LEDGER_COMMIT, LEDGER + day)


def require_daily_budget(api, repository, day):
    require(len(slots(api, repository, day)) < MAX_RESERVATIONS_PER_UTC_DAY,
            'daily reservation budget exhausted')


def claim_slot(api, repository, day, identity):
    """Write first, then count: concurrent writers beyond the daily limit may not spend."""
    name = LEDGER + day
    with reservation_step('ledger_create'):
        slot = api('POST', f'/repos/{repository}/check-runs', {
            'name': name, 'head_sha': LEDGER_COMMIT, 'external_id': identity,
            'status': 'completed', 'conclusion': 'neutral', 'output': {
                'title': 'One automatic review reserved',
                'summary': 'Ledger entry. Do not delete.'}})
    with reservation_step('ledger_readback'):
        rows = slots(api, repository, day)
        require(all(type(row) is dict and type(row.get('id')) is int for row in rows)
                and len({row['id'] for row in rows}) == len(rows), 'invalid ledger')
        mine = [row for row in rows if type(slot.get('id')) is int and row['id'] == slot['id']]
        require(len(mine) == 1 and mine[0].get('name') == name
                and mine[0].get('head_sha') == LEDGER_COMMIT
                and mine[0].get('external_id') == identity
                and (mine[0].get('app') or {}).get('slug') == 'github-actions',
                'ledger readback differs; do not spend')
        first = sorted(row['id'] for row in rows)[:MAX_RESERVATIONS_PER_UTC_DAY]
        require(slot['id'] in first, 'daily reservation budget exhausted')


def require_readback(row, identity, head, check_id):
    require(type(row) is dict and row.get('id') == check_id and row.get('name') == RECEIPT
            and row.get('head_sha') == head and row.get('external_id') == identity
            and row.get('status') == 'in_progress'
            and (row.get('app') or {}).get('slug') == 'github-actions',
            'reservation readback differs; do not spend')
