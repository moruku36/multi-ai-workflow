"""Bind a GitHub workflow_run notification to one current same-repository PR."""
import json
import re

from review_admission import require, require_eligible

SIGNAL_PATH = '.github/workflows/dual-review-pr-signal.yml'


class SignalUnbound(ValueError):
    """GitHub associated no pull request with the signal."""


class PullRequestClosed(ValueError):
    """The signal's pull request was matched live, but has closed since."""


def identity(run):
    """What must be the same in the notification and in a fresh read of its run."""
    actors = [run.get(key) or {} for key in ('actor', 'triggering_actor')]
    return ([run.get(key) for key in (
                'id', 'workflow_id', 'path', 'event', 'status', 'conclusion', 'run_attempt',
                'head_sha', 'head_branch')]
            + [(run.get(key) or {}).get('id') for key in ('repository', 'head_repository')]
            + [actor.get(key) for actor in actors for key in ('id', 'login', 'type')])


def complete(run):
    """Whether the notification identifies its run well enough to read that run again."""
    actors = [run.get(key) or {} for key in ('actor', 'triggering_actor')]
    return (type(run.get('id')) is int and run['id'] > 0
            and type(run.get('workflow_id')) is int and run.get('path') == SIGNAL_PATH
            and isinstance(run.get('head_sha'), str)
            and re.fullmatch('[0-9a-f]{40}', run['head_sha']) is not None
            and all(isinstance(actor, dict) for actor in actors)
            and all(isinstance(name, str) and name for name in (
                run.get('head_branch'), *(actor.get('login') for actor in actors)))
            and all(actor.get('type') == 'User' for actor in actors))


def recover(api, run, repository):
    """GitHub can omit the association at first. Read the same run once; never search or retry."""
    associated = None
    if complete(run):
        try:
            fresh = api('GET', '/repos/' + repository + '/actions/runs/' + str(run['id']))
            if (identity(fresh) == identity(run) and type(fresh.get('pull_requests')) is list
                    and len(fresh['pull_requests']) == 1
                    and fresh['pull_requests'][0]['head']['ref'] == run['head_branch']):
                associated = fresh['pull_requests']
        except Exception:
            pass  # Unreadable or malformed: still unbound.
    if associated is None:
        raise SignalUnbound('signal does not identify exactly one pull request')
    return associated


def save_pin(path, run, pr):
    """Keep what was recovered and verified live, for the later step. Never replaces a file."""
    path.touch(mode=0o600, exist_ok=False)
    path.write_text(json.dumps({'run_id': run['id'], 'pull_requests': [{
        'number': pr['number'], **{side: {
            'ref': pr[side]['ref'], 'sha': pr[side]['sha'], 'repo': {'id': pr[side]['repo']['id']}}
            for side in ('base', 'head')}}]}), encoding='utf-8')


def pinned(path, run):
    """The association saved for this same run. A second recovery could bind another base."""
    try:
        pin = json.loads(path.read_bytes())
        if complete(run) and pin['run_id'] == run['id']:
            return pin['pull_requests']
    except Exception:
        pass  # Absent, partial or malformed: still unbound.
    raise SignalUnbound('signal does not identify exactly one pull request')


def resolve(api, event, repository, event_name, recovery=recover):
    require(event_name == 'workflow_run' and event.get('action') == 'completed',
            'unexpected review event')
    require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository),
            'invalid repository')
    source = event['repository']
    run = event['workflow_run']
    repo_id = source.get('id')
    require(type(repo_id) is int and source.get('full_name') == repository
            and (run.get('repository') or {}).get('id') == repo_id
            and (run.get('head_repository') or {}).get('id') == repo_id,
            'not a same-repository signal')
    require(run.get('event') == 'pull_request' and run.get('status') == 'completed'
            and run.get('conclusion') == 'success' and run.get('run_attempt') == 1,
            'not a successful first-attempt pull request signal')
    associated = run.get('pull_requests')
    recovered = associated == []
    if recovered:
        associated = recovery(api, run, repository)
    require(type(associated) is list and len(associated) == 1,
            'signal does not identify exactly one pull request')
    candidate = associated[0]
    number = candidate.get('number')
    base, head = candidate['base'], candidate['head']
    require(type(number) is int and number > 0 and base.get('ref') == 'main'
            and (base.get('repo') or {}).get('id') == repo_id
            and (head.get('repo') or {}).get('id') == repo_id
            and head.get('sha') == run.get('head_sha')
            and all(isinstance(v, str) and re.fullmatch('[0-9a-f]{40}', v) for v in
                    (base.get('sha'), head.get('sha'))),
            'invalid signal binding')

    prefix = '/repos/' + repository
    workflow = api('GET', prefix + '/actions/workflows/' + SIGNAL_PATH.rsplit('/', 1)[1])
    require(type(run.get('workflow_id')) is int
            and workflow.get('id') == run['workflow_id'] and workflow.get('path') == SIGNAL_PATH,
            'unexpected signal workflow identity')
    require((run.get('actor') or {}).get('type') == 'User'
            and (run.get('triggering_actor') or {}).get('type') == 'User',
            'bots do not start paid reviews')
    pr = api('GET', prefix + '/pulls/' + str(number))
    require((pr.get('user') or {}).get('type') == 'User', 'bots do not start paid reviews')
    require(pr.get('number') == number and pr.get('draft') is False
            and (pr['base'].get('repo') or {}).get('id') == repo_id,
            'pull request is not ready or does not match')
    if pr.get('state') == 'closed':
        raise PullRequestClosed('pull request is not open')
    require_eligible(pr, repository, base['sha'], head['sha'])
    require(not recovered or pr['head'].get('ref') == run['head_branch'],
            'pull request branch does not match the signal')
    return pr
