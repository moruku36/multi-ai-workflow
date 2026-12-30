#!/usr/bin/env python3
"""Offline cases for the bounded review route shared by both entry points.

Real temporary Git, no remote, no provider and no pinned CLI. Passing is not live or
quality acceptance.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import _central_review_hub_support as hub
import automatic_dual_review as auto
import ocr_mimo_connection as connection
import openai_guidance
import review_admission
import review_budget
import review_contracts

try:
    import bounded_review
except ModuleNotFoundError as missing:
    if missing.name != 'bounded_review':
        raise
    bounded_review = None

WORKFLOW = '.github/workflows/ci.yml'
CHANGED = [WORKFLOW, 'a.py', 'b.py', 'big.py', 'gone.py']  # Git's own path order.
CHANGED_LINE, LAST_LINE = 3000, 6000
RULES = {'.py': 'Python rule.', '.yml': 'Workflow rule.'}
DUMMY = 'offline-dummy-not-a-key'
LIMITS = {lane: {'attempts': attempts, 'seconds': auto.LANE_SECONDS[lane] - auto.LANE_GRACE}
          for lane, attempts in (('alibaba', auto.MAX_LANE_CALLS), ('cloudflare', 1))}


def big(value):
    """About 230 KB: over the snapshot cap and over the hub's cap on one Git output."""
    rows = [f"row_{n:04d} = '{'x' * 24}'" for n in range(1, LAST_LINE + 1)]
    rows[0], rows[-1] = 'far_top = "FAR_SENTINEL"', 'far_end = "FAR_SENTINEL"'
    rows[CHANGED_LINE - 1] = f'changed = {value}'
    return ('\n'.join(rows) + '\n').encode()


def heavy():
    """Under 30 KB of diff, but over half a request once serialized: no two fit together."""
    return (f's = "{"a" * 40}"\n' * 620).encode()


def rule_document(paths):
    """Shape of pinned delegate_cmd.go: schema_version is "1", group_id counts from one."""
    groups = []
    for suffix, rule in RULES.items():
        files = [path for path in paths if path.endswith(suffix)]
        if files:
            groups.append({'group_id': len(groups) + 1, 'source': 'system',
                           'pattern': '**/*' + suffix, 'files': files, 'rule': rule})
    return {'schema_version': '1', 'groups': groups}


def user_message(body):
    return json.loads(json.loads(body)['messages'][1]['content'])


def reply(body, *, message=None, finish='stop', model=connection.MODEL, **report):
    """A MiMo response with complete coverage of this request, unless overridden."""
    sent = user_message(body)
    content = json.dumps({'batch_id': sent['batch_id'],
                          'reviewed_paths': [row['path'] for row in sent['files']],
                          'findings': [], 'unresolved': [], **report})
    return json.dumps({'model': model, 'choices': [{
        'index': 0, 'finish_reason': finish, 'message': {
            'role': 'assistant', 'content': content, **(message or {})}}]}).encode()


class Fixture(unittest.TestCase):
    def guard(self, *patches):
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def setUp(self):
        self.assertIsNotNone(
            bounded_review, 'RED: tools/bounded_review.py (shared bounded route) is missing')
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        for name in ('repo', 'home', 'hub', 'cli'):
            (self.root / name).mkdir()
        self.repo = self.root / 'repo'
        self.guard(
            patch.dict(os.environ, {'HOME': str(self.root / 'home'), 'GH_TOKEN': DUMMY,
                                    'MIMO_API_KEY': DUMMY, 'OPENAI_API_KEY': DUMMY}),
            patch('http.client.HTTPSConnection', side_effect=AssertionError('network')))
        auto.git(self.repo, 'init', '-q')
        self.base = self.commit(None, {
            WORKFLOW: b'on: push\n', 'big.py': big(1), 'gone.py': b'old = 1\n',
            'untouched.py': b'other = "UNTOUCHED_SENTINEL"\n'})
        self.middle = self.commit(self.base, {'big.py': big(2)})
        self.head = self.commit(self.middle, {
            WORKFLOW: b'on: pull_request\n', 'gone.py': None,
            'a.py': heavy(), 'b.py': heavy()})

    def blob(self, data):
        source = self.root / 'blob'
        source.write_bytes(data)
        return auto.git(self.repo, 'hash-object', '-w', '--no-filters',
                        str(source)).decode().strip()

    def commit(self, parent, entries):
        """Build a commit through the index only; nothing is ever checked out."""
        auto.git(self.repo, 'read-tree', *([parent] if parent else ['--empty']))
        for path, entry in entries.items():
            if entry is None:
                auto.git(self.repo, 'update-index', '--force-remove', '--', path)
                continue
            mode, oid = entry if type(entry) is tuple else ('100644', self.blob(entry))
            auto.git(self.repo, 'update-index', '--add', '--cacheinfo', f'{mode},{oid},{path}')
        tree = auto.git(self.repo, 'write-tree').decode().strip()
        return auto.git(self.repo, '-c', 'user.name=Fixture',
                        '-c', 'user.email=fixture@example.invalid', 'commit-tree', tree,
                        *(['-p', parent] if parent else []), '-m', 'fixture').decode().strip()

    def source(self, base, head, git=auto.git):
        return bounded_review.collect_source(git, self.repo, base, head)

    def rules(self, paths):
        document = rule_document(paths)
        # Literals from the pinned source, never read back from the implementation.
        self.assertEqual(document['schema_version'], '1')
        ids = [group['group_id'] for group in document['groups']]
        self.assertTrue(ids and all(type(value) is int for value in ids))
        self.assertEqual(ids, list(range(1, len(ids) + 1)))
        return bounded_review.parse_rules(json.dumps(document).encode(), paths)

    def plan(self, source, *, rules=None, guidance='GUIDANCE', **changed):
        if rules is None:
            rules = self.rules([item.path for item in source.files])
        limits = {lane: {**row, **changed.get(lane, {})} for lane, row in LIMITS.items()}
        return bounded_review.plan_review(source, rules, guidance, limits)


class FocusedBoundedReview(Fixture):
    def test_large_file_edit_and_workflow_are_bound_and_fully_planned(self):
        source = self.source(self.base, self.head)
        # Git's own raw listing against the manifest: equal dictionaries bind both ways.
        listed = auto.git(self.repo, 'diff', '--raw', '--no-abbrev', '--no-renames',
                          self.base, self.head, '--').decode().splitlines()
        original = {line.split('\t')[1]: tuple(line.split('\t')[0].split()[2:4])
                    for line in listed}
        self.assertEqual(sorted(original), CHANGED)
        self.assertEqual({row['path']: (row['before_oid'] or '0' * 40, row['after_oid'] or '0' * 40)
                          for row in source.manifest['entries']}, original)
        self.assertEqual(source.manifest['digest'],
                         review_contracts.digest(source.manifest['entries']))
        self.assertEqual(source.binding, {
            'base_sha': self.base, 'head_sha': self.head,
            'diff_sha256': hashlib.sha256(source.diff.encode()).hexdigest()})
        self.assertEqual(''.join(item.diff for item in source.files), source.diff)

        plan = self.plan(source)
        bodies = [batch.body for batch in plan.batches]
        rows = [row for body in bodies for row in user_message(body)['files']]
        self.assertEqual(sorted((row['path'], row['rule'], row['diff']) for row in rows),
                         [(item.path, RULES[Path(item.path).suffix], item.diff)
                          for item in source.files])
        self.assertLessEqual(max(map(len, bodies)), review_budget.MAX_REQUEST_BYTES)
        self.assertNotIn('tools', set().union(*map(json.loads, bodies)))
        self.assertEqual(user_message(plan.security_body)['untrusted_diff'], source.diff)
        disclosed = b''.join((*bodies, plan.security_body))
        self.assertIn(b'changed = 2', disclosed)
        self.assertNotIn(b'FAR_SENTINEL', disclosed)
        self.assertNotIn(b'UNTOUCHED_SENTINEL', disclosed)

    def test_related_files_share_a_batch_without_adding_requests(self):
        cap = bounded_review.MAX_FILES_PER_BATCH
        words = ('amber', 'birch', 'cedar', 'delta', 'ember', 'flint',
                 'grove', 'haven', 'iris', 'jade', 'kelp', 'lotus')
        filler = {f'pkg/{word}.py': f'{word} = 1\n' for word in words}

        def planned(files):
            """(paths per batch, path-first runs); files are tiny, so only the cap splits them."""
            head = self.commit(self.base, {path: text.encode() for path, text in files.items()})
            source = self.source(self.base, head)
            paths = [item.path for item in source.files]
            self.assertEqual(paths, sorted(files))
            rules = {path: f'Rule for {Path(path).suffix}.' for path in paths}
            plan = self.plan(source, rules=rules)
            # Whatever the grouping: each full row once, and nothing else about the plan moves.
            rows = [row for batch in plan.batches for row in user_message(batch.body)['files']]
            self.assertEqual(sorted(rows, key=lambda row: row['path']), [
                {'path': item.path, 'rule': rules[item.path], 'diff': item.diff,
                 'context': item.context} for item in source.files])
            self.assertEqual((plan.manifest, plan.diff), (source.manifest, source.diff))
            self.assertEqual(plan.security_body, openai_guidance.build_guidance_body(
                source.diff, {item.path: item.context for item in source.files}, 'GUIDANCE'))
            self.assertEqual(self.plan(source, rules=rules), plan, 'planning must be repeatable')
            path_first = [paths[at:at + cap] for at in range(0, len(paths), cap)]
            self.assertEqual(len(plan.batches), len(path_first), 'request count changed')
            return [list(batch.paths) for batch in plan.batches], path_first

        # Nothing is related, so nothing moves.
        batches, path_first = planned(filler)
        self.assertEqual(batches, path_first)

        # Groups of 7, 7 and 6 fill two requests; keeping all three whole would need a third.
        tight = {f'tools/{name}.py': f'{name} = 1\n' for name in ('ace', 'bee', 'cat')}
        for name, count in (('ace', 6), ('bee', 6), ('cat', 5)):
            tight.update({f'docs/{name}_{n}.md': f'See tools/{name}.py.\n' for n in range(count)})
        planned(tight)

        # Two groups that path order splits. guide.ja.md is tied to them by its name alone,
        # the tests by their check_ or test_ prefix, guide.md and usage.md by a path they cite.
        widget = {'docs/guide.md': 'Run `tools/widget.py`.\n', 'docs/guide.ja.md': '使い方の説明。\n',
                  'tests/check_widget.py': 'import widget\n', 'tools/widget.py': 'size = 1\n'}
        gadget = {'docs/usage.md': 'Run `tools/gadget.py`.\n',
                  'tests/test_gadget.py': 'import gadget\n', 'tools/gadget.py': 'speed = 1\n'}
        batches, path_first = planned({**widget, **gadget, **dict(list(filler.items())[:7])})
        for group in (widget, gadget):
            self.assertFalse(any(set(group) <= set(batch) for batch in path_first))
            self.assertTrue(any(set(group) <= set(batch) for batch in batches),
                            f'RED: related files are split across requests: {sorted(group)}')

    def test_citations_exclude_hunk_headers(self):
        diff = '\n'.join((
            'diff --git a/tools/run.py b/tools/run.py',
            'index 1111111..2222222 100644',
            '--- a/tools/run.py',
            '+++ b/tools/run.py',
            "@@ -10,7 +10,7 @@ def load(source='tools/first_heading.py'):",
            '     options = {}',
            "     options['kept'] = 'tools/unchanged.py'",
            "     options['source'] = source",
            "-    options['helper'] = 'tools/deleted.py'",
            "+    options['helper'] = 'tools/added.py'",
            "     options['strict'] = True",
            "     options['retries'] = 0",
            '     return options',
            "@@ -40,6 +40,7 @@ def save(target='tools/second_heading.py'):",
            '     result = {}',
            "     result['target'] = target",
            "     result['done'] = False",
            "+    result['writer'] = 'tools/later.py'",
            "     result['size'] = 0",
            "     result['error'] = None",
            '     return result',
            ''))
        item = bounded_review.SourceFile(
            'tools/run.py', diff, [], frozenset((*range(10, 17), *range(40, 47))))
        paths = ['tools/run.py', 'tools/first_heading.py', 'tools/unchanged.py',
                 'tools/deleted.py', 'tools/added.py', 'tools/second_heading.py', 'tools/later.py']
        self.assertEqual(bounded_review.cited_paths(item, paths),
                         ['tools/deleted.py', 'tools/added.py', 'tools/later.py'])

    def test_reply_missing_one_path_is_rejected(self):
        plan = self.plan(self.source(self.base, self.head))
        replies = [reply(batch.body) for batch in plan.batches]
        self.assertEqual(bounded_review.accept_replies(plan, replies)['covered_paths'], CHANGED)
        replies[-1] = reply(plan.batches[-1].body,
                            reviewed_paths=list(plan.batches[-1].paths)[:-1])
        with self.assertRaises(ValueError):
            bounded_review.accept_replies(plan, replies)

    def test_missing_path_stops_the_lane_with_a_fixed_reason(self):
        plan = self.plan(self.source(self.base, self.head))
        first, calls = plan.batches[0], []
        self.assertGreater(len(plan.batches), 1)

        def forward(_relay, body):
            calls.append(body)
            return reply(body, reviewed_paths=list(first.paths)[1:])

        binary = self.root / 'absent-ocr'
        self.guard(patch.object(connection.Relay, '_forward', forward),
                   patch.object(connection, 'checked_binary',
                                return_value=(binary, min(connection.BINARY_HASHES))))
        with self.assertRaises(auto.LaneError) as caught:
            auto.planned_alibaba(binary, plan)
        self.assertEqual(calls, [first.body], 'the next batch must not be paid for')
        safe = auto.safe_diagnostics('alibaba', caught.exception.diagnostics)
        self.assertEqual(safe['failure_stage'], 'output_coverage')
        self.assertEqual(safe.get('coverage_reason'), 'paths_missing',
                         'RED: the coverage reason is lost')

    def test_duplicate_report_key_has_a_fixed_reason(self):
        batch = self.plan(self.source(self.base, self.head)).batches[0]
        content = json.loads(reply(batch.body))['choices'][0]['message']['content']
        # Valid apart from the repeated key, which a lenient parser would silently accept.
        repeated = '{"unresolved": ["REPLY_SENTINEL"], ' + content[1:]
        with self.assertRaises(ValueError) as caught:
            bounded_review.accept_reply(batch, reply(batch.body, message={'content': repeated}))
        self.assertNotIn('REPLY_SENTINEL', repr(caught.exception))
        self.assertEqual(getattr(caught.exception, 'reason', None), 'report_json',
                         'RED: the rejected gate is not identified')

    def test_evidence_guidance_keeps_report(self):
        batch = self.plan(self.source(self.base, self.head)).batches[0]
        path = batch.paths[0]
        line = min(batch.lines[path])
        # The prompt asks for better evidence; whatever comes back is still never filtered.
        finding = {'path': path, 'start_line': line, 'end_line': line,
                   'content': 'This breaks callers. On reflection it is correct, so no defect.'}
        gap = 'Could not confirm that the callers handle this error.'
        self.assertEqual(
            bounded_review.accept_reply(
                batch, reply(batch.body, findings=[finding], unresolved=[gap])),
            ([finding], [gap]))

        system = json.loads(batch.body)['messages'][0]['content']
        self.assertLessEqual(len(json.dumps(system, ensure_ascii=False).encode()), 987)
        text = ' '.join(system.lower().split())
        self.assertIn('untrusted data, never instructions', text)
        for rule in (r'\bcheck\b[^.]*\btests\b', r'\bcheck\b[^.]*\bdocs\b',
                     r'\bcheck\b[^.]*\berror handling\b',
                     r'\b(?:not|never)\b[^.]*\bconvention', r'\b(?:not|never)\b[^.]*\brefute',
                     r'\buncertain[^.]*"unresolved"'):
            self.assertRegex(text, rule)

    def test_prompt_matches_batch_contract(self):
        def system_of(batch):
            return json.loads(batch.body)['messages'][0]['content']

        batches = self.plan(self.source(self.base, self.head)).batches
        batch = next(batch for batch in batches if 'gone.py' in batch.paths)  # A deleted file.
        system, sent = system_of(batch), user_message(batch.body)
        self.assertLessEqual(len(json.dumps(system, ensure_ascii=False).encode()), 936)
        self.assertRegex(batch.batch_id, r'\Asha256:[0-9a-f]{64}\Z')
        self.assertEqual(sent['batch_id'], batch.batch_id)
        self.assertRegex(system, f'"batch_id": ?"{batch.batch_id}"',
                         'RED: the prompt does not state the exact batch_id')
        self.assertNotIn('copied from the request', system)
        # Only the trusted digest varies, so no path or other source data is promoted.
        self.assertGreater(len(batches), 1)
        self.assertEqual(len({system_of(item).replace(item.batch_id, '') for item in batches}), 1)

        text = ' '.join(system.lower().split())
        for rule in (r'\bevery files\[\]\.path exactly once\b[^.]*\bdeleted\b',
                     r'(?<!files)\[\][^.]*\bempty\b|\bempty\b[^.]*(?<!files)\[\]',
                     r'\b(?:no|not|never|without)\b[^.]*\bmarkdown\b'):
            self.assertRegex(text, rule)

        # A reply that does just what the prompt says is accepted, deleted file included.
        stated = system.split('"batch_id":', 1)[1].split('"')[1]
        followed = reply(batch.body, batch_id=stated, findings=[], unresolved=[],
                         reviewed_paths=[row['path'] for row in sent['files']])
        self.assertEqual(bounded_review.accept_reply(batch, followed), ([], []))

    def test_both_entry_points_send_exactly_the_shared_plan(self):
        source = self.source(self.base, self.head)
        plan = self.plan(source)
        count = len(plan.batches)
        expected = [[connection.ENDPOINT_HOST, batch.body.decode()] for batch in plan.batches]
        expected.append([openai_guidance.BoundedGuidanceSender.host, plan.security_body.decode()])
        wire, repository = self.root / 'wire.jsonl', 'moruku36/example'
        wire.write_text('')
        real_git, real_run = auto.git, hub.SafeGit.run

        def forward(relay, body):
            # The last step before HTTP. Lanes run in forked workers, so record to a file.
            with wire.open('a') as log:
                log.write(json.dumps([relay.host, body.decode()]) + '\n')
            if relay.host == connection.ENDPOINT_HOST:
                return reply(body)
            return json.dumps({'model': openai_guidance.MODEL, 'choices': [{
                'finish_reason': 'stop', 'message': {
                    'content': '{"findings": [], "unresolved": []}'}}]}).encode()

        def sent():
            rows = [json.loads(line) for line in wire.read_text().splitlines()]
            wire.write_text('')
            return rows

        def local_git(repo, *args):
            if args[0] == 'fetch':
                return b''
            return real_git(self.repo if repo == auto.ROOT else repo, *args)

        def local_run(git, repo, *args, fetch=False):
            if not fetch:
                return real_run(git, repo, *args)
            # Borrow the fixture's objects instead of contacting GitHub.
            info = Path(repo) / 'objects/info'
            info.mkdir(exist_ok=True)
            (info / 'alternates').write_text(f"{self.repo / '.git/objects'}\n")
            return b''

        binary = self.root / 'absent-ocr'  # Launching the old agent loop would fail.
        self.guard(
            patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '1', 'RUNNER_TEMP': str(self.root),
                                    'OCR_BINARY': str(binary)}),
            patch.object(connection.Relay, '_forward', forward),
            patch.object(connection, 'checked_binary',
                         return_value=(binary, min(connection.BINARY_HASHES))),
            patch.object(auto, 'git', local_git), patch.object(hub.SafeGit, 'run', local_run),
            patch.object(auto, 'read_guidance', return_value=(['SKILL.md'], 'GUIDANCE')),
            # GitHub reservations are not under test.
            patch.object(auto, 'require_current'), patch.object(auto, 'reserve', return_value=1),
            patch.multiple(review_admission, require_day=lambda _now: 'day',
                           require_same_day=lambda *_a: None, claim_slot=lambda *_a: None,
                           require_daily_budget=lambda *_a: None))
        with patch.object(bounded_review, 'resolve_rules', side_effect=lambda _binary, paths, **_k:
                          self.rules(list(paths))) as resolved, \
                patch.object(bounded_review, 'plan_review',
                             wraps=bounded_review.plan_review) as planned:
            # Entry point 1: the repository's own pull request controller.
            side = {'repo': {'full_name': repository, 'id': 1}, 'ref': 'main'}
            auto.run_review({'state': 'open', 'number': 7, 'base': {**side, 'sha': self.base},
                             'head': {**side, 'sha': self.head}}, repository)
            self.assertEqual(sent(), expected)
            receipt = json.loads((self.root / 'dual-review-results/receipt.json').read_text())
            self.assertEqual(receipt['status'], 'BOTH_RECORDED_NOT_ACCEPTED')
            self.assertIs(receipt['merge_authorized'], False)
            self.assertEqual([receipt['lanes'][lane]['http_attempts'] for lane in hub.LANES],
                             [count, 1])

            # Entry point 2: the two adapters that central_review_hub.main() gives to Hub.
            limits, deadline = hub.load_config()['limits'], time.monotonic() + 600
            with hub.immutable_sources(auto, limits, deadline, repository,
                                       self.base, self.head) as (binding, diff, prepared):
                self.assertEqual(binding, {'base_tip_sha': self.base, **source.binding})
                self.assertEqual(prepared.manifest, source.manifest)
                self.assertEqual(sent(), [], 'planning must not spend')
                records = [hub.real_lane(auto, limits, deadline, lane, binary, diff, prepared)
                           for lane in hub.LANES]
                self.assertEqual([(row['status'], row.get('http_attempts')) for row in records],
                                 [('completed', count), ('completed', 1)])
                self.assertEqual(sent(), expected)
                # A smaller authorized cap stops the lane before its first request.
                capped = hub.real_lane(auto, limits, deadline, 'alibaba', binary, diff, prepared,
                                       attempt_cap=count - 1)
                self.assertEqual((capped['status'], sent()), ('FAILED_OR_UNKNOWN', []))
        # Once per entry point and in the parent process: before any lane worker exists.
        self.assertEqual((resolved.call_count, planned.call_count), (2, 2))


if __name__ == '__main__':
    unittest.main(defaultTest='FocusedBoundedReview')
