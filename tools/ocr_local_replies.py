"""Answer two planning questions of the pinned CLI locally, so its calls stay bounded.

The CLI v1.13.7 asks a model how to group four or more files, then spends at least
two calls per group plus one to plan each larger group. The model's grouping alone
could exhaust the attempt cap after the review was paid for. Grouping needs no
review judgment: it must only name every file once and keep each request small.

A request is recognized by the exact pinned prompt and nothing else. Anything
unrecognized is forwarded as before, so a changed CLI degrades to more calls and
can never skip a review. Coverage is still verified from the CLI's own output.
"""
from __future__ import annotations

import hashlib
import json
import re

# From prompts/*.md at b1dcffb0729f3f2e3e47170968a5014a2e035580.
GROUPING_SYSTEM = '4e36ac6c76fa980cd843ca462465d780654895bf41c07d58aa3704cfdac1055e'
# The text before {{plan_tools}}.
PLAN_SYSTEM_PREFIX = (399, 'a1118b9adec60c33765d03b83d68301a07001122fbf82563c5b692adc677e38f')
GROUPING_USER = (
    'Group the following changed files:\n\n',
    '\n\n\nRespond with a JSON array, where "files" holds the integer indices shown in brackets '
    'beside each file:\n[{"label": "short theme description", "files": [0, 1]}]')
ENTRY = re.compile(r'\[([0-9]{1,2})\] (?:ADDED|MODIFIED|RENAMED)   (.+) \(\+[0-9]+/-[0-9]+\)\Z')
NO_OTHER_FILES = ('Other files changed in this update (not in this review group):\n'
                  '<other_changed_files>\n\n</other_changed_files>\n\n')
MAX_FILES_PER_GROUP = 10  # The CLI's own limit.
# Serialized diff bytes per group. A request is capped at 65,536 bytes and also holds
# about 12 KiB of prompt and rules and the replies of earlier rounds.
MAX_GROUP_BYTES = 38000
NO_PLAN = 'No separate plan. Review every supplied change.'


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def serialized(text):
    """Bytes of the text in the CLI's request. Measured with the pinned build: its encoder
    differs from json.dumps only in escaping U+2028 and U+2029 (six bytes, not three)."""
    extra = 3 * (text.count('\u2028') + text.count('\u2029'))
    return len(json.dumps(text, ensure_ascii=False).encode()) + extra


def groups(paths, sizes):
    """Indices in order, split only by size and file count; every index exactly once."""
    result, current, used = [], [], 0
    for index, path in enumerate(paths):
        size = sizes.get(path, MAX_GROUP_BYTES)
        if current and (used + size > MAX_GROUP_BYTES or len(current) == MAX_FILES_PER_GROUP):
            result.append(current)
            current, used = [], 0
        current.append(index)
        used += size
    return result + [current] if current else result


def listed_paths(user):
    """The numbered file list of a grouping request, or None if it is not exactly that."""
    before, after = GROUPING_USER
    if not (user.startswith(before) and user.endswith(after)):
        return None
    paths = []
    for number, line in enumerate(user[len(before):-len(after)].split('\n')):
        found = ENTRY.match(line)
        if found is None or int(found[1]) != number:
            return None
        paths.append(found[2])
    return paths if len(set(paths)) == len(paths) else None


def answer(payload, sizes):
    """Reply text for a recognized planning request, or None to forward it."""
    messages = payload.get('messages')
    if (payload.get('tools') or type(messages) is not list
            or [type(m) is dict and m.get('role') for m in messages] != ['system', 'user']):
        return None
    system, user = messages[0].get('content'), messages[1].get('content')
    if type(system) is not str or type(user) is not str:
        return None
    if digest(system) == GROUPING_SYSTEM:
        paths = listed_paths(user)
        if not paths or not set(paths) <= set(sizes):
            return None
        return json.dumps([{'label': 'change set', 'files': files}
                           for files in groups(paths, sizes)])
    length, expected = PLAN_SYSTEM_PREFIX
    if digest(system[:length]) == expected:
        # One group holding every file keeps its plan; several groups cannot afford it. The
        # prompt starts with the files outside the group, before any text from the diff.
        return None if user.startswith(NO_OTHER_FILES) else NO_PLAN
    return None


def completion(model, text):
    return json.dumps({
        'id': 'local', 'object': 'chat.completion', 'created': 0, 'model': model,
        'choices': [{'index': 0, 'finish_reason': 'stop',
                     'message': {'role': 'assistant', 'content': text}}],
        'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}}).encode()
