"""Rebuild a MiMo reply from validated fields before the pinned CLI may see it.

Two JSON parsers may disagree about duplicate or unusual fields, so the original
bytes are never forwarded: the CLI receives only what was checked here.
"""
from __future__ import annotations

import json

REVIEW_TOOLS = frozenset(('task_done', 'code_comment'))
USAGE = ('prompt_tokens', 'completion_tokens', 'total_tokens')


class UnexpectedTools(ValueError):
    """The reply asks for a tool outside the output-only list."""


def require(condition):
    if not condition:
        raise ValueError('reply shape rejected')


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def tool_call(call):
    require(type(call) is dict and type(call.get('function')) is dict)
    name, arguments = call['function'].get('name'), call['function'].get('arguments')
    if type(name) is not str or name not in REVIEW_TOOLS:
        raise UnexpectedTools('unlisted tool call rejected')
    require(type(arguments) is str and type(call.get('id')) is str and call['id'])
    require(call.get('type') in (None, 'function'))
    return {'id': call['id'], 'type': 'function',
            'function': {'name': name, 'arguments': arguments}}


def canonical(raw):
    data = json.loads(raw, object_pairs_hook=unique)
    require(type(data) is dict and type(data.get('model')) is str)
    choices = data.get('choices')
    require(type(choices) is list and len(choices) == 1 and type(choices[0]) is dict)
    message, finish = choices[0].get('message'), choices[0].get('finish_reason')
    require(type(message) is dict and type(finish) is str)
    if message.get('function_call'):
        raise UnexpectedTools('legacy function call rejected')
    content, calls = message.get('content'), message.get('tool_calls')
    require(content is None or type(content) is str)
    require(calls is None or type(calls) is list)
    rebuilt = {'role': 'assistant', 'content': content}
    refusal = message.get('refusal')
    require(refusal is None or type(refusal) is str)
    if refusal:  # Kept, so that later validation cannot mistake it for an answer.
        rebuilt['refusal'] = refusal
    if calls:
        rebuilt['tool_calls'] = [tool_call(call) for call in calls]
    if type(message.get('reasoning_content')) is str:
        rebuilt['reasoning_content'] = message['reasoning_content']
    usage = data.get('usage') if type(data.get('usage')) is dict else {}
    result = {'object': 'chat.completion', 'model': data['model'], 'choices': [
        {'index': 0, 'finish_reason': finish, 'message': rebuilt}],
        'usage': {key: usage[key] for key in USAGE
                  if type(usage.get(key)) is int and usage[key] >= 0}}
    if type(data.get('id')) is str:
        result['id'] = data['id']
    if type(data.get('created')) is int:
        result['created'] = data['created']
    return json.dumps(result).encode()
