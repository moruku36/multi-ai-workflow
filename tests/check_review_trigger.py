"""Offline checks for the GitHub signal admission boundary."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import review_trigger

REPO = 'example/repo'
BASE, HEAD = 'a' * 40, 'b' * 40
REPOSITORY = {'id': 44, 'full_name': REPO}
PR = {'number': 42, 'state': 'open', 'draft': False,
      'base': {'ref': 'main', 'sha': BASE, 'repo': REPOSITORY},
      'head': {'ref': 'feature', 'sha': HEAD, 'repo': REPOSITORY}}
RUN = {'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
       'run_attempt': 1, 'workflow_id': 17, 'head_sha': HEAD,
       'repository': {'id': 44}, 'head_repository': {'id': 44},
       'pull_requests': [PR]}
EVENT = {'action': 'completed', 'repository': REPOSITORY, 'workflow_run': RUN}
SIGNAL = {'id': 17, 'path': review_trigger.SIGNAL_PATH}


class Trigger(unittest.TestCase):
    def test_current_pr_is_read_directly_from_github(self):
        api = Mock(side_effect=[SIGNAL, PR])
        self.assertIs(review_trigger.resolve(api, EVENT, REPO, 'workflow_run'), PR)
        self.assertEqual(api.call_args_list, [
            call('GET', '/repos/example/repo/actions/workflows/dual-review-pr-signal.yml'),
            call('GET', '/repos/example/repo/pulls/42')])

    def test_unsupported_notifications_stop_before_any_lookup(self):
        for change in ({'event': 'push'}, {'status': 'in_progress'}, {'conclusion': 'cancelled'},
                       {'run_attempt': 2}, {'head_repository': {'id': 55}},
                       {'pull_requests': []}, {'pull_requests': [PR, PR]},
                       {'head_sha': BASE}):
            with self.subTest(change=change):
                api = Mock()
                event = {**EVENT, 'workflow_run': {**RUN, **change}}
                with self.assertRaises(ValueError):
                    review_trigger.resolve(api, event, REPO, 'workflow_run')
                api.assert_not_called()
        with self.assertRaises(ValueError):
            review_trigger.resolve(Mock(), EVENT, REPO, 'pull_request_target')

    def test_workflow_identity_is_not_just_its_name(self):
        for change in ({'id': 19}, {'path': '.github/workflows/unrelated.yml'}):
            api = Mock(return_value={**SIGNAL, **change})
            with self.assertRaises(ValueError):
                review_trigger.resolve(api, EVENT, REPO, 'workflow_run')
            api.assert_called_once()

    def test_stale_closed_draft_retargeted_or_fork_pull_request_stops(self):
        for change in ({'state': 'closed'}, {'draft': True}, {'number': 43},
                       {'head': {**PR['head'], 'sha': BASE}},
                       {'head': {**PR['head'], 'repo': {'id': 55, 'full_name': 'x/fork'}}},
                       {'base': {**PR['base'], 'sha': HEAD}},
                       {'base': {**PR['base'], 'ref': 'dev'}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                review_trigger.resolve(Mock(side_effect=[SIGNAL, {**PR, **change}]),
                                       deepcopy(EVENT), REPO, 'workflow_run')


if __name__ == '__main__':
    unittest.main()
