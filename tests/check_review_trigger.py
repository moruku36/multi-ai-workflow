"""Offline checks for the GitHub signal admission boundary."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import json
import re
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import automatic_dual_review as auto
import check_review_preflight as preflight
import review_trigger

ROOT = Path(__file__).resolve().parents[1]
REPO = 'example/repo'
BASE, HEAD = 'a' * 40, 'b' * 40
REPOSITORY = {'id': 44, 'full_name': REPO}
USER, BOT = {'login': 'owner', 'type': 'User'}, {'login': 'dependabot[bot]', 'type': 'Bot'}
PR = {'number': 42, 'state': 'open', 'draft': False, 'user': USER,
      'base': {'ref': 'main', 'sha': BASE, 'repo': REPOSITORY},
      'head': {'ref': 'feature', 'sha': HEAD, 'repo': REPOSITORY}}


def minimal(pr):
    """What GitHub puts in workflow_run.pull_requests: no state, draft, user or full_name."""
    return {'id': 1, 'number': pr['number'], 'url': 'https://api.example.invalid/pr', **{
        side: {'ref': pr[side].get('ref', 'feature'), 'sha': pr[side]['sha'],
               'repo': {'id': pr[side]['repo']['id'], 'name': 'repo', 'url': 'https://x.invalid'}}
        for side in ('base', 'head')}}


RUN = {'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
       'run_attempt': 1, 'workflow_id': 17, 'head_sha': HEAD,
       'repository': {'id': 44}, 'head_repository': {'id': 44},
       'actor': USER, 'triggering_actor': USER, 'pull_requests': [minimal(PR)]}
EVENT = {'action': 'completed', 'repository': REPOSITORY, 'workflow_run': RUN}
SIGNAL = {'id': 17, 'path': review_trigger.SIGNAL_PATH}


class Trigger(unittest.TestCase):
    def test_current_pr_is_read_directly_from_github(self):
        api = Mock(side_effect=[SIGNAL, PR])
        self.assertIs(review_trigger.resolve(api, EVENT, REPO, 'workflow_run'), PR)
        self.assertEqual(api.call_args_list, [
            call('GET', '/repos/example/repo/actions/workflows/dual-review-pr-signal.yml'),
            call('GET', '/repos/example/repo/pulls/42')])

    def test_missing_association_is_recovered_from_one_read_of_the_same_run(self):
        run = {**RUN, 'id': 900, 'path': review_trigger.SIGNAL_PATH, 'head_branch': 'feature'}
        event = {**EVENT, 'workflow_run': {**run, 'pull_requests': []}}
        api = Mock(side_effect=[run, SIGNAL, PR])
        self.assertIs(review_trigger.resolve(api, event, REPO, 'workflow_run'), PR)
        self.assertEqual(api.call_args_list, [
            call('GET', '/repos/example/repo/actions/runs/900'),
            call('GET', '/repos/example/repo/actions/workflows/dual-review-pr-signal.yml'),
            call('GET', '/repos/example/repo/pulls/42')])

    def test_unsupported_notifications_stop_before_any_lookup(self):
        for change in ({'event': 'push'}, {'status': 'in_progress'}, {'conclusion': 'cancelled'},
                       {'run_attempt': 2}, {'head_repository': {'id': 55}},
                       {'pull_requests': []}, {'pull_requests': [minimal(PR), minimal(PR)]},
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
        for change in ({'state': 'closed'}, {'draft': True}, {'number': 43}, {'user': BOT},
                       {'user': None},
                       {'head': {**PR['head'], 'sha': BASE}},
                       {'head': {**PR['head'], 'repo': {'id': 55, 'full_name': 'x/fork'}}},
                       {'base': {**PR['base'], 'sha': HEAD}},
                       {'base': {**PR['base'], 'ref': 'dev'}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                review_trigger.resolve(Mock(side_effect=[SIGNAL, {**PR, **change}]),
                                       deepcopy(EVENT), REPO, 'workflow_run')


class Entry(unittest.TestCase):
    """The real entry points, so that removing the signal check cannot go unnoticed."""

    def start(self, h, **run):
        preflight.ready(h)
        h.pr.update(draft=False, user=dict(USER))
        repo = h.pr['base']['repo']
        event = {'action': 'completed', 'repository': repo, 'workflow_run': {
            'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
            'run_attempt': 1, 'workflow_id': 17, 'head_sha': preflight.HEAD, 'repository': repo,
            'head_repository': repo, 'actor': USER, 'triggering_actor': USER,
            'pull_requests': [minimal(h.pr)], **run}}
        auto.Path.read_text.return_value = json.dumps(event)
        auto.os.environ['GITHUB_EVENT_NAME'] = 'workflow_run'
        h.workflow, inner = dict(SIGNAL), h.api.side_effect
        h.api.side_effect = lambda method, path, payload=None: (
            h.workflow if '/actions/workflows/' in path else inner(method, path, payload))

    def untouched(self, h):
        for seam in (h.git, h.reserve, h.alibaba, h.cloudflare):
            seam.assert_not_called()
        self.assertEqual({c.args[0] for c in h.api.call_args_list} - {'GET'}, set())
        self.assertFalse(h.receipt.parent.exists())

    def test_main_reviews_the_pull_request_the_signal_identifies(self):
        with preflight.offline() as h:
            self.start(h)
            auto.entry([])
            h.alibaba.assert_called_once()
            h.cloudflare.assert_called_once()
            saved = json.loads(h.receipt.read_bytes())
            self.assertEqual((saved['base_tip_sha'], saved['head_sha'], saved['status']),
                             (preflight.BASE, preflight.HEAD, 'BOTH_RECORDED_NOT_ACCEPTED'))

    def rejections(self):
        """Each way a notification can be wrong, applied to a started harness."""
        fork = {'id': 2, 'full_name': 'stranger/fork'}
        yield lambda h: self.start(h, head_repository=fork)
        yield lambda h: self.start(h, conclusion='failure')
        yield lambda h: self.start(h, run_attempt=2)
        yield lambda h: self.start(h, pull_requests=[])
        yield lambda h: self.start(h, head_sha='f' * 40)
        for who in (BOT, None):
            yield lambda h, who=who: self.start(h, actor=who)
            yield lambda h, who=who: self.start(h, triggering_actor=who)

        def after(change):
            return lambda h: (self.start(h), change(h))
        yield after(lambda h: h.workflow.update(path='.github/workflows/other.yml'))
        yield after(lambda h: h.workflow.update(id=18))
        yield after(lambda h: h.pr.update(draft=True))
        yield after(lambda h: h.pr.update(user=dict(BOT)))
        yield after(lambda h: h.pr.update(state='closed'))
        yield after(lambda h: h.pr['head'].update(sha='f' * 40))
        yield after(lambda h: h.pr['head'].update(repo=fork))
        yield after(lambda h: auto.os.environ.update(GITHUB_EVENT_NAME='pull_request_target'))
        yield after(lambda h: auto.os.environ.update(GITHUB_RUN_ATTEMPT='2'))

    def test_both_entries_reject_every_wrong_notification_before_anything_else(self):
        for argv in ([], ['verify-signal']):
            for number, prepare in enumerate(self.rejections()):
                with self.subTest(argv=argv, number=number), preflight.offline() as h:
                    prepare(h)
                    with self.assertRaises(ValueError):
                        auto.entry(argv)
                    self.untouched(h)

    def test_verify_signal_accepts_a_current_signal_and_only_reads(self):
        with preflight.offline() as h:
            self.start(h)
            auto.entry(['verify-signal'])
            self.untouched(h)

    def test_verify_signal_names_an_unbound_signal_without_any_lookup(self):
        with preflight.offline() as h, redirect_stdout(StringIO()) as out:
            self.start(h, pull_requests=[])
            with self.assertRaises(ValueError):
                auto.entry(['verify-signal'])
            self.untouched(h)
            h.api.assert_not_called()
            self.assertEqual(out.getvalue(), 'Review not started: signal_unbound\n')

    def test_verify_signal_names_a_matched_pull_request_that_has_closed(self):
        with preflight.offline() as h, redirect_stdout(StringIO()) as out:
            self.start(h)
            h.pr['state'] = 'closed'
            with self.assertRaises(ValueError):
                auto.entry(['verify-signal'])
            self.untouched(h)
            self.assertEqual(h.api.call_args, call('GET', '/repos/example/repo/pulls/1'))
            self.assertEqual(out.getvalue(), 'Review not started: pr_closed\n')

    def test_main_checks_the_signal_again_after_verify_signal(self):
        with preflight.offline() as h:
            self.start(h)
            auto.entry(['verify-signal'])
            h.pr['draft'] = True
            with self.assertRaises(ValueError):
                auto.entry([])
            self.untouched(h)

    def start_unassociated(self, h):
        """A complete signal without its association; a fresh read shows the live PR's."""
        self.start(h, id=900, path=review_trigger.SIGNAL_PATH, head_branch='feature',
                   pull_requests=[])
        h.pr['head']['ref'] = 'feature'
        run = json.loads(auto.Path.read_text.return_value)['workflow_run']
        h.fresh, inner = {}, h.api.side_effect
        h.api.side_effect = lambda method, path, payload=None: (
            {**run, 'pull_requests': [minimal(h.pr)], **h.fresh}
            if path.endswith('/actions/runs/900') else inner(method, path, payload))

    def test_recovered_signal_is_verified_and_then_reviewed(self):
        with preflight.offline() as h:
            self.start_unassociated(h)
            auto.entry(['verify-signal'])
            self.untouched(h)
            auto.entry([])
            h.alibaba.assert_called_once()
            h.cloudflare.assert_called_once()
            saved = json.loads(h.receipt.read_bytes())
            self.assertEqual((saved['base_tip_sha'], saved['head_sha'], saved['status']),
                             (preflight.BASE, preflight.HEAD, 'BOTH_RECORDED_NOT_ACCEPTED'))

    def test_recovered_base_cannot_move_between_verify_signal_and_main(self):
        with preflight.offline() as h:
            self.start_unassociated(h)
            auto.entry(['verify-signal'])
            # Association, live PR and main all agree on the new base; only the first
            # verification can tell that it is not the one that was verified.
            h.pr['base']['sha'] = h.tip = 'd' * 40
            with self.assertRaisesRegex(ValueError, '^pull request moved$'):
                auto.entry([])
            self.untouched(h)
            reads = [c for c in h.api.call_args_list if '/actions/runs/' in c.args[1]]
            self.assertEqual(len(reads), 1)

    def test_unrecovered_signal_stays_unbound_after_one_read(self):
        for name, change in (
                ('still empty', lambda pr: {'pull_requests': []}),
                ('another run', lambda pr: {'id': 901}),
                ('ambiguous', lambda pr: {'pull_requests': [minimal(pr), minimal(pr)]})):
            with (self.subTest(name), preflight.offline() as h,
                  redirect_stdout(StringIO()) as out):
                self.start_unassociated(h)
                h.fresh = change(h.pr)
                with self.assertRaises(review_trigger.SignalUnbound):
                    auto.entry(['verify-signal'])
                self.untouched(h)
                self.assertEqual(h.api.call_args_list,
                                 [call('GET', '/repos/example/repo/actions/runs/900')])
                self.assertEqual(out.getvalue(), 'Review not started: signal_unbound\n')

    def test_unassociated_signal_rejects_malformed_actors_without_lookup(self):
        for change in ({'actor': 'owner'}, {'triggering_actor': [USER]}):
            with (self.subTest(change=change), preflight.offline() as h,
                  redirect_stdout(StringIO()) as out):
                self.start_unassociated(h)
                event = json.loads(auto.Path.read_text.return_value)
                event['workflow_run'].update(change)
                auto.Path.read_text.return_value = json.dumps(event)
                with self.assertRaises(review_trigger.SignalUnbound):
                    auto.entry(['verify-signal'])
                self.untouched(h)
                h.api.assert_not_called()
                self.assertEqual(out.getvalue(), 'Review not started: signal_unbound\n')

    def test_unknown_entry_points_run_nothing(self):
        with preflight.offline() as h:
            self.start(h)
            for argv in (['main'], ['publish', 'x'], ['verify-signal', 'x'], ['']):
                with self.assertRaises(ValueError):
                    auto.entry(argv)
            self.untouched(h)
            h.api.assert_not_called()

    def test_publish_entry_only_publishes(self):
        with patch.object(auto, 'publish') as publish, patch.object(auto, 'main') as main:
            auto.entry(['publish'])
            publish.assert_called_once_with()
            main.assert_not_called()


class Workflow(unittest.TestCase):
    """The parts of the workflow files that the trust boundary depends on."""

    def setUp(self):
        folder = ROOT / '.github/workflows'
        self.review = (folder / 'automatic-dual-review.yml').read_text(encoding='utf-8')
        self.signal = (folder / 'dual-review-pr-signal.yml').read_text(encoding='utf-8')
        self.steps = re.split(r'(?m)^      - ', self.review)[1:]

    def named(self, text):
        found = [step for step in self.steps if text in step]
        self.assertEqual(len(found), 1, text)
        return found[0]

    def test_run_is_shown_first_without_code_or_provider_keys(self):
        first = self.steps[0]
        self.assertIn('id: status', first)
        self.assertIn('name=dual-review-run', first)
        self.assertIn('status=in_progress', first)
        self.assertIn('HEAD_SHA: ${{ github.event.workflow_run.head_sha }}', first)
        self.assertNotIn('secrets.', first)
        # Event data reaches the shell only through the environment.
        self.assertNotIn('${{', first.split('run: |', 1)[1])
        self.assertNotIn('continue-on-error', self.review)

    def test_outcome_is_reported_last_whatever_happened(self):
        last = self.steps[-1]
        self.assertIn("if: always() && steps.status.outcome == 'success'", last)
        self.assertIn('JOB_STATUS: ${{ job.status }}', last)
        self.assertIn('*) conclusion=failure', last)
        self.assertNotIn('secrets.', last)
        self.assertNotIn('${{', last.split('run: |', 1)[1])
        # It must never be mistaken for, or overwrite, the review receipt.
        self.assertNotIn('name=dual-review-receipt', self.review)

    def test_both_status_steps_link_the_run_log_in_the_summary(self):
        url = ('RUN_URL: ${{ github.server_url }}/${{ github.repository }}'
               '/actions/runs/${{ github.run_id }}')
        for step in (self.steps[0], self.steps[-1]):
            self.assertIn(url, step)
            self.assertIn('-f "output[summary]=[Open the run log]($RUN_URL).', step)
            self.assertNotIn('details_url=', step)

    def test_signal_is_verified_before_the_keys_and_the_cli(self):
        order = [self.steps.index(self.named(text)) for text in (
            'id: status', 'AUTOMATIC_REVIEW_ENABLED }}', 'actions/checkout@',
            'automatic_dual_review.py verify-signal', 'open-code-review/releases', 'id: review',
            'id: receipt', 'automatic_dual_review.py publish', 'JOB_STATUS:')]
        self.assertEqual(order, sorted(order))
        self.assertEqual([s for s in self.steps if 'secrets.' in s], [self.named('id: review')])

    def test_job_accepts_only_first_successful_same_repository_signals_on_main(self):
        condition = self.review.split('    if: >-\n', 1)[1].split('    #', 1)[0]
        self.assertEqual([part.strip() for part in condition.split('&&')], [
            "github.ref == 'refs/heads/main'",
            "github.event.workflow_run.event == 'pull_request'",
            "github.event.workflow_run.conclusion == 'success'",
            'github.event.workflow_run.run_attempt == 1',
            'github.event.workflow_run.head_repository.id == github.event.repository.id'])
        name = self.signal.splitlines()[0].removeprefix('name: ')
        self.assertIn('    workflows: [' + name + ']\n', self.review)

    def test_signal_has_no_permissions_code_or_secrets(self):
        self.assertIn('\npermissions: {}\n', self.signal)
        for text in ('uses:', 'secrets.', 'pull_request_target', 'actions/', 'permissions: write'):
            self.assertNotIn(text, self.signal)
        condition = re.search(r'(?m)^    if: \$\{\{ (.*) \}\}$', self.signal).group(1)
        self.assertEqual(condition.split(' && '), [
            'github.event.pull_request.head.repo.id == github.event.repository.id',
            '!github.event.pull_request.draft',
            "github.event.pull_request.user.type == 'User'",
            "github.actor != 'dependabot[bot]'"])

    def test_signal_warns_against_early_merge_and_recovered_receipts_are_named(self):
        with self.subTest('signal summary'):
            self.assertTrue(self.signal.startswith('name: Dual review PR signal\n'))
            self.assertIn('\njobs:\n  signal:\n', self.signal)
            shell = self.signal.split('        run: ', 1)[1]
            self.assertRegex(shell, r'(?i)wait for .*dual-review-receipt.* before merging'
                                    r'.*>> "\$GITHUB_STEP_SUMMARY"')
            # Static text: the job condition stays the only expression in the file.
            self.assertEqual(re.findall(r'\$\w*', shell), ['$GITHUB_STEP_SUMMARY'])
            self.assertEqual(self.signal.count('${{'), 1)
        with self.subTest('artifact name'):
            self.assertIn(
                "\n          name: dual-review-${{ github.event.workflow_run.pull_requests[0].number"
                " || format('signal-{0}', github.event.workflow_run.id) }}"
                '-${{ github.event.workflow_run.head_sha }}-${{ github.run_attempt }}\n',
                self.named('id: receipt'))

    def test_skipped_notifications_never_enter_the_concurrency_group(self):
        self.assertNotRegex(self.review, r'(?m)^concurrency:')
        self.assertIn('\n    concurrency:\n      group: automatic-dual-review\n'
                      '      cancel-in-progress: false\n', self.review)


if __name__ == '__main__':
    unittest.main()
