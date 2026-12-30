"""Bind a GitHub workflow_run notification to one current same-repository PR."""
import re

from review_admission import require, require_eligible

SIGNAL_PATH = '.github/workflows/dual-review-pr-signal.yml'


class SignalUnbound(ValueError):
    """GitHub associated no pull request with the signal."""


class PullRequestClosed(ValueError):
    """The signal's pull request was matched live, but has closed since."""


def resolve(api, event, repository, event_name):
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
    if associated == []:
        raise SignalUnbound('signal does not identify exactly one pull request')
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
    return pr
