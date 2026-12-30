"""Offline checks of source preflight: reject before reserving, or reserve and run both lanes."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import automatic_dual_review as auto

BASE, HEAD, MERGE = 'a' * 40, 'b' * 40, 'c' * 40
DIFF = b'PRIVATE_SOURCE_DIFF\n'
SOURCES = {'sample.py': ['PRIVATE_BEFORE\n', 'PRIVATE_AFTER\n']}
TREE = b'100644 blob ' + b'e' * 40 + b'\tsample.py\0'
BINDING = {'base_sha': MERGE, 'head_sha': HEAD, 'diff_sha256': 'd' * 64}


class StrictSnapshots(dict):
    """Whole before/after files. Unlike a production plan, they carry no manifest."""
    manifest = None


def strict_preparation(repo, base, head, *, seconds=None):
    """COMPATIBILITY ONLY: the earlier preparation, with the real collect and guidance limit.

    Cases using offline() cover admission, reservation, lane and receipt handling around it.
    Production uses auto.prepare_review, which check_bounded_review covers; it never comes here.
    """
    binding, diff, snapshots = auto.collect(repo, base, head)
    auto.require_guidance_fits(diff, snapshots)
    return binding, diff, StrictSnapshots(snapshots)


@contextmanager
def offline():
    # Only temporary receipt I/O is real; no ambient credentials or crypto.
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        enter = stack.enter_context
        repo = {'full_name': 'example/repo', 'id': 1}
        pr = {'number': 1, 'state': 'open', 'base': {'sha': BASE, 'ref': 'main', 'repo': repo},
              'head': {'sha': HEAD, 'repo': dict(repo)}}
        event = {'pull_request': pr}
        enter(patch.dict(auto.os.environ, {
            'GITHUB_EVENT_PATH': str(Path(tmp) / 'event.json'),
            'GITHUB_REPOSITORY': 'example/repo', 'RUNNER_TEMP': tmp, 'GITHUB_RUN_ATTEMPT': '1',
            'MIMO_API_KEY': 'PRIVATE_DUMMY_KEY', 'OPENAI_API_KEY': 'PRIVATE_OTHER_KEY', 'OCR_BINARY': '/offline/ocr'}, clear=True))
        enter(patch.object(auto.Path, 'read_text', return_value=json.dumps(event)))
        enter(patch.object(auto.dual_review, 'verify_skill', return_value='offline'))
        enter(patch.object(auto.subprocess, 'run', side_effect=AssertionError('process')))
        enter(patch.object(auto.http.client, 'HTTPSConnection', side_effect=AssertionError('network')))
        h = SimpleNamespace(receipt=Path(tmp) / 'dual-review-results/receipt.json', order=Mock())
        h.git = enter(patch.object(auto, 'git'))
        h.digest = enter(patch.object(auto.hashlib, 'sha256'))
        h.digest.return_value.hexdigest.return_value = BINDING['diff_sha256']
        # Successive live PR reads; the last one repeats.
        h.pr, h.event, h.live = pr, json.loads(json.dumps(event)), [pr]
        h.tip, h.suites, h.ledger, h.ends, h.patched = BASE, 5, [], {}, []
        h.outcome = Path(tmp) / 'dual-review-publish.json'
        h.now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        enter(patch.object(auto, 'datetime', SimpleNamespace(now=lambda _zone: h.now)))

        def inline(lane, run, end):  # Real forked workers have their own cases.
            h.ends[lane] = end
            return run()

        enter(patch.object(auto, 'supervise', inline))

        def api(method, path, payload=None):
            if method == 'PATCH':
                h.patched.append(payload)
                return {}
            if method == 'POST':
                row = {**payload, 'id': 7, 'app': {'slug': 'github-actions'}}
                if payload['name'].startswith('dual-review-budget-'):
                    h.ledger.append({**row, 'id': 1000})
                    return {'id': 1000}
                h.posted = row
                return {'id': 7}
            if path.endswith('/git/ref/heads/main'):
                return {'ref': 'refs/heads/main', 'object': {'sha': h.tip}}
            if '/check-suites' in path:
                return {'total_count': h.suites}
            if path.endswith('/pulls/1'):
                return h.live.pop(0) if len(h.live) > 1 else h.live[0]
            if path.endswith('/check-runs/7'):
                return h.posted
            rows = [] if 'check_name=dual-review-receipt' in path else h.ledger
            return {'total_count': len(rows), 'check_runs': rows}

        h.api = enter(patch.object(auto, 'api', side_effect=api))
        enter(patch.object(auto, 'prepare_review', strict_preparation))
        h.collect = enter(patch.object(auto, 'collect', wraps=auto.collect))
        h.reserve = enter(patch.object(auto, 'reserve', wraps=auto.reserve))
        h.alibaba = enter(patch.object(auto, 'alibaba',
                          return_value={'findings': [], 'unresolved': []}))
        h.cloudflare = enter(patch.object(auto, 'cloudflare',
                             return_value={'findings': [], 'unresolved': []}))
        for name in ('collect', 'reserve', 'alibaba', 'cloudflare'):
            h.order.attach_mock(getattr(h, name), name)
        yield h


def ready(h):
    h.git.side_effect = [b'', MERGE.encode(), DIFF, b'sample.py\0', TREE,
        b'15', SOURCES['sample.py'][0].encode(), TREE,
        b'14', SOURCES['sample.py'][1].encode()]


class ReviewPreflight(unittest.TestCase):
    def test_oversized_collect_rejects_before_reservation(self):
        with offline() as h:
            h.git.side_effect = [b'', MERGE.encode(), DIFF, b'sample.py\0', TREE,
                                 str(auto.MAX_SNAPSHOT_BYTES + 1).encode()]
            with self.assertRaises(ValueError) as stopped:
                auto.run_review(h.event['pull_request'], 'example/repo')
            self.assertEqual(str(stopped.exception), 'source snapshots exceed budget')
            h.collect.assert_called_once_with(auto.ROOT, BASE, HEAD)
            h.reserve.assert_not_called()
            h.api.assert_not_called()
            h.alibaba.assert_not_called()
            h.cloudflare.assert_not_called()
            h.digest.assert_not_called()
            self.assertEqual(h.git.call_count, 6)
            text = h.receipt.read_bytes().decode()
            self.assertEqual(json.loads(text), {
                'schema_version': '1.0', 'base_tip_sha': BASE, 'head_sha': HEAD,
                'merge_authorized': False, 'review_quality_accepted': False,
                'independence': 'NOT_VERIFIED_BUILDER_NOT_CHECKED',
                'status': 'PREFLIGHT_REJECTED', 'lanes': {}})
            self.assertNotIn(str(stopped.exception), text)
            self.assertNotIn('PRIVATE', text)
            self.assertNotIn(auto.connection.MODEL, text)

    def test_bounded_control_path_rejection_names_the_next_action(self):
        production = auto.prepare_review  # offline() replaces it with strict_preparation.
        with offline() as h, patch.object(auto, 'prepare_review', production):
            h.git.side_effect = [b'', MERGE.encode(), DIFF, b'.github/PRIVATE/config.json\0']
            with self.assertRaises(auto.review_admission.SourceRejected) as stopped:
                auto.run_review(h.event['pull_request'], 'example/repo')
            self.assertIs(stopped.exception.reason,
                          auto.review_admission.SourceReason.CONTROL_PATH)
            h.collect.assert_called_once_with(auto.ROOT, BASE, HEAD, bounded=True)
            self.assertEqual(h.git.call_count, 4)
            for seam in (h.api, h.reserve, h.alibaba, h.cloudflare):
                seam.assert_not_called()
            self.assertFalse(h.outcome.exists())
            text = h.receipt.read_bytes().decode()
            for private in (str(stopped.exception), 'PRIVATE', 'config.json'):
                self.assertNotIn(private, text)
            self.assertEqual(json.loads(text), {
                'schema_version': '1.0', 'base_tip_sha': BASE, 'head_sha': HEAD,
                'merge_authorized': False, 'review_quality_accepted': False,
                'independence': 'NOT_VERIFIED_BUILDER_NOT_CHECKED',
                'status': 'PREFLIGHT_REJECTED', 'lanes': {},
                'source_reason': 'control_path',
                'next_action': 'separate_independent_review'})

    def test_ready_collect_reserve_both_lanes_immutable(self):
        with offline() as h:
            ready(h)
            auto.run_review(h.event['pull_request'], 'example/repo')
            self.assertEqual(h.order.mock_calls, [
                call.collect(auto.ROOT, BASE, HEAD), call.reserve('example/repo', BASE, HEAD),
                call.alibaba(Path('/offline/ocr'), SOURCES, attempt_deadline=ANY),
                call.cloudflare(DIFF.decode(), SOURCES, attempt_deadline=ANY)])
            self.assertEqual(h.git.call_args_list[0],
                             call(auto.ROOT, 'fetch', '--no-tags', 'origin', BASE, HEAD))
            h.digest.assert_called_once_with(DIFF)
            posts = [c.args for c in h.api.call_args_list if c.args[0] == 'POST']
            self.assertEqual([p[2]['name'].rsplit('-', 3)[0] for p in posts][1], 'dual-review-budget')
            self.assertEqual((len(posts), len(h.ledger)), (2, 1))
            reservation = posts[0]
            self.assertEqual(reservation[:2], ('POST', '/repos/example/repo/check-runs'))
            self.assertEqual(reservation[2]['external_id'], BASE + ':' + HEAD)
            self.assertEqual(reservation[2]['head_sha'], HEAD)
            saved = json.loads(h.receipt.read_bytes())
            self.assertEqual(saved['base_tip_sha'], BASE)
            self.assertEqual({k: saved[k] for k in BINDING}, BINDING)
            self.assertEqual(saved['status'], 'BOTH_RECORDED_NOT_ACCEPTED')
            self.assertEqual({k: v['status'] for k, v in saved['lanes'].items()},
                             {'alibaba': 'completed', 'cloudflare': 'completed'})
            self.assertEqual({k: saved['lanes']['alibaba'][k] for k in BINDING}, BINDING)
            self.assertEqual({k: saved['lanes']['cloudflare'][k] for k in BINDING}, BINDING)
            self.assertFalse(saved['merge_authorized'])
            self.assertFalse(saved['review_quality_accepted'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
