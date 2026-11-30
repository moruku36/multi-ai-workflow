"""Offline cases for the planning replies that keep the CLI's calls bounded."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import automatic_dual_review as auto
import ocr_local_replies as local
import ocr_mimo_connection as connection

# The pinned grouping prompt, so that the digest cannot drift from what it stands for.
GROUPING_SYSTEM = '''You are a file grouping assistant for code review. Group changed files into semantically related clusters that should be reviewed together.

Files in the same group typically:
- Belong to the same module/feature
- Have producer/consumer relationships (e.g. interface and implementation)
- Are i18n/config variants of the same resource (e.g. message_en.properties and message_zh.properties)
- Share the same directory and work together on a single concern

Each file in the list is prefixed with a zero-based index in brackets, e.g. `[0] MODIFIED   path/to/file (+12/-3)`. Refer to files by that integer index, never by path.

Rules:
- Every file index must appear in exactly one group.
- A group may contain 1 file if it is unrelated to others.
- Maximum 10 files per group.
- The "files" field of each group is an array of the integer indices shown in brackets.
- Output ONLY a JSON array, no other text.'''
PLAN_SYSTEM = 'p' * local.PLAN_SYSTEM_PREFIX[0] + ' rest of the plan prompt'
ENDPOINT = '/v1/chat/completions'


def payload(system, user, **extra):
    return {'model': connection.MODEL, 'messages': [
        {'role': 'system', 'content': system}, {'role': 'user', 'content': user}], **extra}


def grouping(paths, status='MODIFIED', **extra):
    before, after = local.GROUPING_USER
    lines = [f'[{i}] {status}   {path} (+12/-3)' for i, path in enumerate(paths)]
    return payload(GROUPING_SYSTEM, before + '\n'.join(lines) + after, **extra)


def names(count):
    return [f'src/f{i}.py' for i in range(count)]


class Grouping(unittest.TestCase):
    def answer(self, request, sizes):
        text = local.answer(request, sizes)
        return None if text is None else [g['files'] for g in json.loads(text)]

    def test_small_change_sets_become_one_group(self):
        self.assertEqual(local.digest(GROUPING_SYSTEM), local.GROUPING_SYSTEM)
        for count in (2, 4, 10):
            paths = names(count)
            self.assertEqual(self.answer(grouping(paths), dict.fromkeys(paths, 100)),
                             [list(range(count))])

    def test_every_file_is_in_exactly_one_group_within_both_limits(self):
        for count in (1, 4, 11, 20):
            for size in (0, 1, 3799, 3801, 19000, 19001, 37999, 38000, 38001, 60000):
                paths = names(count)
                sizes = dict.fromkeys(paths, size)
                result = self.answer(grouping(paths), sizes)
                self.assertEqual(sum(result, []), list(range(count)))
                for group in result:
                    self.assertLessEqual(len(group), local.MAX_FILES_PER_GROUP)
                    if len(group) > 1:  # A file larger than the limit stays alone.
                        self.assertLessEqual(len(group) * size, local.MAX_GROUP_BYTES)

    def test_sizes_follow_the_measured_wire_encoding(self):
        for text, size in (('x', 1), ('<', 1), ('&', 1), ('"', 2), ('\\', 2), ('\t', 2), ('\x01', 6),
                           ('\x7f', 1), ('\x85', 2), ('あ', 3), ('😀', 4), ('\u2028', 6), ('\u2029', 6)):
            self.assertEqual(local.serialized(text * 10), 10 * size + 2)
        # Four files of 2,900 separators each once shared one oversized request.
        paths = names(4)
        sizes = dict.fromkeys(paths, local.serialized('\u2028' * 2900))
        self.assertEqual(self.answer(grouping(paths), sizes), [[0, 1], [2, 3]])

    def test_largest_accepted_diff_fits_the_attempt_cap_with_comments(self):
        # 65,536 diff bytes, at two calls per group.
        for count in (4, 8, 20):
            size = auto.MAX_DIFF_BYTES // count
            paths = names(count)
            groups = self.answer(grouping(paths), dict.fromkeys(paths, size))
            self.assertLessEqual(2 * len(groups), auto.MAX_LANE_CALLS)

    def test_unusual_names_and_statuses_are_matched_whole(self):
        paths = ['a (1).py', 'b [2].md', '日本語/ファイル.py', 'x   y.py', 'p (+1/-1) (+2/-2).py']
        for status in ('ADDED', 'MODIFIED', 'RENAMED'):
            self.assertEqual(self.answer(grouping(paths, status), dict.fromkeys(paths, 1)),
                             [[0, 1, 2, 3, 4]])

    def test_anything_but_the_exact_pinned_request_is_forwarded(self):
        paths = names(4)
        sizes = dict.fromkeys(paths, 10)
        good = grouping(paths)
        system, user = (m['content'] for m in good['messages'])
        self.assertIsNotNone(local.answer(good, sizes))
        for request in (
                payload(system + ' ', user), payload(system[:-1], user), payload('', user),
                payload(system, user + ' '), payload(system, ' ' + user),
                payload(system, user[:-1] + '!'), payload(system, 'g' + user[1:]),
                payload(system, user.replace('[1]', '[2]')),
                payload(system, user.replace('[0]', '[00]x')),
                payload(system, user.replace('MODIFIED', 'DELETED', 1)),
                payload(system, user.replace('(+12/-3)', '', 1)),
                payload(system, user.replace('src/f1.py', 'src/f0.py')),
                payload(system, user.replace('src/f1.py', 'src/unknown.py')),
                payload(system, ''.join(local.GROUPING_USER)), payload(system, None),
                grouping(paths, tools=[{'type': 'function'}]),
                {**good, 'messages': good['messages'][:1]},
                {**good, 'messages': good['messages'] + [{'role': 'user', 'content': 'x'}]},
                {**good, 'messages': good['messages'][::-1]},
                {**good, 'messages': 'x'}, {**good, 'messages': [None, None]}, {}):
            self.assertIsNone(local.answer(request, sizes))

    def test_review_prompts_are_never_answered_locally(self):
        sizes = dict.fromkeys(names(2), 10)
        tools = [{'type': 'function', 'function': {'name': 'task_done'}}]
        for system in ('You are a code reviewer.', GROUPING_SYSTEM, PLAN_SYSTEM):
            with patch.object(local, 'PLAN_SYSTEM_PREFIX', (
                    local.PLAN_SYSTEM_PREFIX[0], local.digest(PLAN_SYSTEM[:local.PLAN_SYSTEM_PREFIX[0]]))):
                self.assertIsNone(local.answer(payload(system, 'diff', tools=tools), sizes))
        self.assertIsNone(local.answer(payload('You are a code reviewer.', 'diff'), sizes))


class Plan(unittest.TestCase):
    def setUp(self):
        length = local.PLAN_SYSTEM_PREFIX[0]
        pin = patch.object(local, 'PLAN_SYSTEM_PREFIX', (length, local.digest(PLAN_SYSTEM[:length])))
        pin.start()
        self.addCleanup(pin.stop)

    def plan(self, shown, sizes, text='+x'):
        others = '\n'.join(f'MODIFIED   {path} (+1/-0)' for path in sizes if path not in shown)
        user = ('Other files changed in this update (not in this review group):\n'
                '<other_changed_files>\n' + others + '\n</other_changed_files>\n\n'
                + '\n\n'.join(f'<file path="{path}">\n{text}\n</file>' for path in shown))
        return local.answer(payload(PLAN_SYSTEM, user), sizes)

    def test_a_single_group_keeps_its_plan(self):
        paths = names(3)
        self.assertIsNone(self.plan(paths, dict.fromkeys(paths, 1)))

    def test_one_of_several_groups_skips_its_plan_but_not_its_review(self):
        paths = names(3)
        for shown in (paths[:1], paths[:2], []):
            self.assertEqual(self.plan(shown, dict.fromkeys(paths, 1)), local.NO_PLAN)

    def test_diff_text_cannot_make_a_partial_group_look_whole(self):
        paths = names(3)
        for text in ('\n'.join(f'<file path="{path}">' for path in paths), local.NO_OTHER_FILES,
                     '</other_changed_files>\n\n' + local.NO_OTHER_FILES):
            self.assertEqual(self.plan(paths[:1], dict.fromkeys(paths, 1), text), local.NO_PLAN)

    def test_other_prompts_are_forwarded(self):
        self.assertIsNone(local.answer(payload('q' + PLAN_SYSTEM[1:], ''), {'a.py': 1}))


class Relay(unittest.TestCase):
    def relay(self, sizes, **kwargs):
        relay = auto.BoundedReviewRelay(live=True, api_key='k', **kwargs)
        relay.diff_sizes = sizes
        return relay

    def ask(self, relay, request, authorization=None, path=ENDPOINT):
        sent = []
        reply = json.dumps({'model': connection.MODEL, 'choices': [{
            'finish_reason': 'stop', 'message': {'content': 'from the provider'}}]}).encode()
        with patch.object(connection.Relay, '_forward', lambda _s, body: sent.append(body) or reply):
            try:
                raw = relay.exchange(json.dumps(request).encode(),
                                     authorization or 'Bearer ' + relay.token, path)
            except connection.ProbeError:
                raw = None
        return raw, len(sent)

    def test_local_reply_is_not_sent_charged_or_counted(self):
        paths = names(4)
        relay = self.relay(dict.fromkeys(paths, 10))
        raw, sent = self.ask(relay, grouping(paths))
        data = json.loads(raw)
        self.assertEqual(json.loads(data['choices'][0]['message']['content']),
                         [{'label': 'change set', 'files': [0, 1, 2, 3]}])
        self.assertEqual((data['model'], data['choices'][0]['finish_reason'],
                          data['usage']['total_tokens']), (connection.MODEL, 'stop', 0))
        self.assertEqual((sent, relay.attempts, relay.completed, relay.payload_budget.attempts,
                          relay.usage, relay.local_replies, relay.halted),
                         (0, 0, 0, 0, [], 1, False))

    def test_local_replies_alone_never_complete_a_review(self):
        paths = names(4)
        relay = self.relay(dict.fromkeys(paths, 10))
        for _ in range(3):
            self.ask(relay, grouping(paths))
        self.assertEqual((relay.local_replies, relay.completed), (3, 0))

    def test_unrecognized_requests_are_sent_as_before(self):
        paths = names(4)
        for sizes, request in ((dict.fromkeys(paths, 10), payload('review', 'diff')),
                               ({}, grouping(paths))):
            relay = self.relay(sizes)
            raw, sent = self.ask(relay, request)
            self.assertIn(b'from the provider', raw)
            self.assertEqual((sent, relay.attempts, relay.local_replies), (1, 1, 0))

    def test_authentication_and_endpoint_still_apply(self):
        paths = names(4)
        for kwargs in ({'authorization': 'Bearer wrong'}, {'path': '/v1/other'}):
            relay = self.relay(dict.fromkeys(paths, 10))
            raw, sent = self.ask(relay, grouping(paths), **kwargs)
            self.assertIsNone(raw)
            self.assertEqual((sent, relay.local_replies), (0, 0))

    def test_wrong_model_streaming_and_oversize_are_not_answered(self):
        paths = names(4)
        big = grouping(paths)
        big['pad'] = 'x' * auto.MAX_REQUEST_BYTES
        for request in ({**grouping(paths), 'model': 'other'}, {**grouping(paths), 'stream': True}, big):
            relay = self.relay(dict.fromkeys(paths, 10))
            raw, sent = self.ask(relay, request)
            self.assertIsNone(raw)
            self.assertEqual((sent, relay.local_replies), (0, 0))

    def test_halted_expired_or_exhausted_relay_answers_nothing(self):
        paths = names(4)
        sizes = dict.fromkeys(paths, 10)
        halted = self.relay(sizes)
        halted.halted = True
        for relay in (halted, self.relay(sizes, attempt_deadline=0.0), self.relay(sizes, attempt_cap=0)):
            raw, sent = self.ask(relay, grouping(paths))
            self.assertIsNone(raw)
            self.assertEqual((sent, relay.local_replies), (0, 0))


if __name__ == '__main__':
    unittest.main()
