#!/usr/bin/env python3
"""Trusted PR controller. Never execute PR code. No automatic API retries."""
from __future__ import annotations
from datetime import datetime, timezone
import hashlib
import http.client
from http.server import HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time

import dual_review
import ocr_local_replies
import ocr_mimo_connection as connection
from ocr_mimo_review import MAX_CALLS, ReviewRelay
from ocr_review_diagnostics import (
    LaneError, observe_response_reason, relay_diagnostics, safe_usage)
from ocr_review_diagnostics import safe_diagnostics as _base_safe_diagnostics
from ocr_review_handler import review_handler
from openai_guidance import BoundedGuidanceSender, SYSTEM, build_guidance_body  # noqa: F401
from review_budget import (  # noqa: F401 (re-exported limits)
    BudgetExceeded, MAX_CUMULATIVE_PAYLOAD_BYTES, MAX_GUIDANCE_REQUEST_BYTES,
    MAX_REQUEST_BYTES, PayloadBudget, effective_attempt_cap)
import review_admission
from review_contracts import receipt_conclusion
from review_lane_worker import supervise
import review_providers
import review_response
import review_trigger

ROOT = Path(__file__).resolve().parents[1]
MAX_SOURCE = 65536  # Compatibility name; no caller may raise this via PR input.
MAX_DIFF_BYTES = 65536
MAX_SNAPSHOT_BYTES = 65536
MAX_LANE_CALLS = MAX_CALLS
LANE_SECONDS = {'alibaba': 175, 'cloudflare': 185}  # Worker killed; the job allows 600.
LANE_GRACE = 5  # The lane stops itself this long before its worker is killed.
MAX_OUTPUT_TOKENS = 2048
_MAX_FAILURE_OUTPUT_BYTES = 262144
_CLI_RUN_FAILURE_FIELD = 'cli_run_failure_classification'
_CLI_REQUEST_CONTEXT_TIMEOUT_FIELD = 'cli_request_context_timeout'
CLI_RUN_FAILURE_CLASSIFICATIONS = frozenset((
    'input', 'configuration', 'timeout', 'cancelled', 'budget', 'internal', 'unknown'))


class BoundedReviewRelay(ReviewRelay):
    def __init__(self, *, attempt_cap=None, attempt_deadline=None, **kwargs):
        super().__init__(**kwargs)
        self.attempt_deadline = attempt_deadline
        self.stop_reason = None
        self.attempt_cap = effective_attempt_cap(attempt_cap, MAX_LANE_CALLS)
        self.payload_budget = PayloadBudget(self.attempt_cap)
        # Serialized diff size of every reviewed file; empty forwards everything.
        self.diff_sizes, self.local_replies = {}, 0

    def local_reply(self, raw, authorization, path):
        """A locally known planning answer. Never sent, charged or counted as an attempt."""
        if (path != '/v1/chat/completions' or len(raw) > MAX_REQUEST_BYTES
                or not secrets.compare_digest(authorization, f'Bearer {self.token}')):
            return None
        try:
            payload = json.loads(raw)
            if payload.get('model') != connection.MODEL or payload.get('stream') not in (None, False):
                return None
            text = ocr_local_replies.answer(payload, self.diff_sizes)
        except Exception:
            return None  # The inherited exchange decides about anything unusual.
        if text is None:
            return None
        self.local_replies += 1
        return ocr_local_replies.completion(connection.MODEL, text)

    def exchange(self, raw, authorization, path):
        # Stop before the inherited exchange increments its HTTP-attempt count.
        # The inherited eight-call ceiling and request/model gates still apply.
        expired = (self.attempt_deadline is not None
                   and time.monotonic() >= self.attempt_deadline)
        if self.halted or self.attempts >= self.attempt_cap or expired:
            if not self.halted:
                self.stop_reason = ('attempt_cap' if self.attempts >= self.attempt_cap
                                    else 'deadline')
            self.halted = True
            raise connection.ProbeError('review stopped; outcome may be unknown')
        reply = self.local_reply(raw, authorization, path)
        return super().exchange(raw, authorization, path) if reply is None else reply

    def _forward(self, body):
        if self.attempt_deadline is not None and time.monotonic() >= self.attempt_deadline:
            self.halted = True
            self.stop_reason = 'deadline'
            raise connection.ProbeError('authorization expired')
        if self.attempt_deadline is not None:
            self.timeout = min(connection.REQUEST_TIMEOUT,
                               max(0.001, self.attempt_deadline - time.monotonic()))
        # Override CLI thinking settings at the final automatic sender.
        payload = json.loads(body)
        payload['thinking'] = {'type': 'disabled'}
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.payload_budget.reserve(body)
        except BudgetExceeded as exc:
            self.halted = True
            self.stop_reason = exc.reason
            raise
        response = super()._forward(body)
        # Before rebuilding: the rebuilt reply is smaller than what was read.
        if len(response) > connection.MAX_RESPONSE_BYTES:
            self.halted = True
            self.response_reason = 'malformed_response'
            raise connection.ProbeError('response exceeds byte ceiling')
        # Observe before inherited ReviewRelay validation replaces the failure.
        observe_response_reason('alibaba', self, response)
        # --tools limits what the CLI advertises, not what it dispatches.
        try:
            return review_response.canonical(response)
        except review_response.UnexpectedTools:
            self.response_reason = 'unexpected_tools'
        except Exception:
            self.response_reason = getattr(self, 'response_reason', None) or 'malformed_response'
        self.halted = True
        raise connection.ProbeError('provider reply rejected')


def git(repo, *args):
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0', GIT_ATTR_NOSYSTEM='1')
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args],
                          cwd=repo, env=env, check=True, capture_output=True,
                          timeout=30).stdout


def collect(repo, base, head):
    """Inspect Git blobs, not a PR checkout. Reject unsupported/oversized inputs."""
    for sha in (base, head):
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ValueError('immutable SHA required')
    base = git(repo, 'merge-base', base, head).decode().strip()
    raw = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames',
              '--binary', base, head, '--')
    if not raw:
        raise ValueError('empty, binary or oversized diff')
    if len(raw) > MAX_DIFF_BYTES:
        raise review_admission.SourceRejected(
            review_admission.SourceReason.DIFF_LIMIT,
            'empty, binary or oversized diff')
    if b'GIT binary patch' in raw:
        raise review_admission.SourceRejected(
            review_admission.SourceReason.UNSUPPORTED_BLOB,
            'empty, binary or oversized diff')
    paths = git(repo, 'diff', '--name-only', '--no-renames', '-z',
                base, head, '--').decode().split('\0')[:-1]
    if len(paths) > 20:
        raise review_admission.SourceRejected(
            review_admission.SourceReason.PATH_LIMIT,
            'too many changed paths')
    review_admission.reject_control_paths(paths)
    snapshots, total = {}, 0
    for path in paths:
        if (not path or path.startswith('/') or '\\' in path or
                any(p.lower() in ('', '.', '..', '.git') for p in path.split('/'))):
            raise ValueError('unsupported source path')
        pair = []
        for sha in (base, head):
            entry = git(repo, 'ls-tree', '-z', sha, '--', ':(literal)' + path)
            data = None
            if entry:
                mode, kind, oid = entry.split(b'\t', 1)[0].split()
                if mode != b'100644' or kind != b'blob':
                    raise review_admission.SourceRejected(
                        review_admission.SourceReason.UNSUPPORTED_BLOB,
                        'symlinks and submodules unsupported')
                total += int(git(repo, 'cat-file', '-s', oid.decode()))
                if total > MAX_SNAPSHOT_BYTES:
                    raise review_admission.SourceRejected(
                        review_admission.SourceReason.SNAPSHOT_LIMIT,
                        'source snapshots exceed budget')
                blob = git(repo, 'cat-file', 'blob', oid.decode())
                try:
                    data = blob.decode('utf-8')
                except UnicodeDecodeError as exc:
                    raise review_admission.SourceRejected(
                        review_admission.SourceReason.UNSUPPORTED_BLOB,
                        str(exc)) from exc
                if '\0' in data:
                    raise review_admission.SourceRejected(
                        review_admission.SourceReason.UNSUPPORTED_BLOB,
                        'binary source')
            pair.append(data)
        snapshots[path] = pair
    return {'base_sha': base, 'head_sha': head,
            'diff_sha256': hashlib.sha256(raw).hexdigest()}, raw.decode(), snapshots


def validate_findings(findings, snapshots):
    if not isinstance(findings, list) or len(findings) > 100:
        raise ValueError('invalid findings')
    for f in findings:
        source = snapshots.get(f.get('path'), [None, None])[1]
        if (source is None or type(f.get('start_line')) is not int
                or type(f.get('end_line')) is not int
                or not 1 <= f['start_line'] <= f['end_line'] <= len(source.splitlines())
                or not isinstance(f.get('content'), str) or not f['content'].strip()):
            raise ValueError('invalid finding location')
    return findings


def safe_diagnostics(lane, values=None):
    """Project the base diagnostics and optional OCR failure observations."""
    result = _base_safe_diagnostics(lane, values)
    if (lane == 'alibaba' and result['failure_stage'] == 'cli_exit_nonzero'
            and result['cli_exit_code'] not in (None, 0) and type(values) is dict):
        classification = values.get(_CLI_RUN_FAILURE_FIELD)
        if type(classification) is str and classification in CLI_RUN_FAILURE_CLASSIFICATIONS:
            result[_CLI_RUN_FAILURE_FIELD] = classification
        if values.get(_CLI_REQUEST_CONTEXT_TIMEOUT_FIELD) is True:
            result[_CLI_REQUEST_CONTEXT_TIMEOUT_FIELD] = True
    return result


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _reject_json_constant(_value):
    raise ValueError()


def _output_stamp(info):
    if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and 0 <= info.st_size <= _MAX_FAILURE_OUTPUT_BYTES):
        # Reading can update atime.
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _has_request_context_timeout(report, run_id):
    if ('\0' in run_id or type(report) is not dict
            or report.get('schema_version') != 'ocr.llm-retry-report/v1'):
        return False
    requests = report.get('requests')
    if type(requests) is not list:
        return False
    for request in requests:
        if type(request) is not dict or request.get('outcome') != 'failed':
            continue
        attempts = request.get('attempts')
        if type(attempts) is not list or not attempts:
            continue
        last = attempts[-1]
        if (type(last) is not dict or last.get('outcome') != 'error'
                or last.get('error_class') != 'timeout' or last.get('failure_phase') != 'context'):
            continue
        number = request.get('request_no')
        fields = [request.get(key) for key in ('provider', 'model', 'file_path', 'task_type')]
        if (type(number) is not int or number <= 0 or not all(fields[1:])
                or any(type(field) is not str or '\0' in field for field in fields)):
            continue
        try:
            raw = '\0'.join(('ocr.llm-request/v1', run_id, *fields, str(number), '')).encode()
        except ValueError:
            continue
        if hashlib.sha256(raw).hexdigest() == request.get('logical_request_id'):
            return True
    return False


def _read_cli_failure_diagnostics(output):
    """Read the failed CLI's exact --output leaf in the caller's private scratch directory."""
    try:
        named = output.lstat()
        stamp = _output_stamp(named)
        if stamp is None:
            return {}
        with open(output, 'rb', opener=lambda path, flags:
                  os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
            fd = source.fileno()
            if _output_stamp(os.fstat(fd)) != stamp:
                return {}
            raw = source.read(_MAX_FAILURE_OUTPUT_BYTES + 1)
            if (len(raw) != named.st_size or _output_stamp(os.fstat(fd)) != stamp
                    or _output_stamp(output.lstat()) != stamp):
                return {}
        envelope = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_json_object,
                              parse_constant=_reject_json_constant)
        manifest = envelope['manifest']
        execution = manifest['execution']
        run_id, elapsed = manifest['run_id'], manifest['elapsed_ms']
        # The pinned v1.13.7 environment endpoint omits both provider keys.
        if (envelope['status'] != 'failed' or manifest['terminal_state'] != 'failed'
                or manifest['schema_version'] != 'ocr.run-manifest/v1'
                or manifest['operation'] != 'review' or manifest['input']['mode'] != 'workspace'
                or envelope['llm'] != {'model': connection.MODEL}
                or execution['model'] != connection.MODEL or 'provider' in execution
                or execution['ocr_version'] != 'v1.13.7'
                or type(run_id) is not str or not run_id
                or envelope.get('session_id', run_id) != run_id or 'parent_run_id' in manifest
                or type(manifest['repository']) is not dict or type(manifest['coverage']) is not dict
                or type(elapsed) is not int or elapsed < 0):
            return {}
        diagnostics = {}
        # Item-only failures may omit run_failure from the failed review.
        failure = manifest.get('run_failure')
        if (type(failure) is dict and not failure.keys() - {'classification', 'reason'}
                and type(failure.get('reason', '')) is str):
            classification = failure.get('classification')
            if type(classification) is str and classification in CLI_RUN_FAILURE_CLASSIFICATIONS:
                diagnostics[_CLI_RUN_FAILURE_FIELD] = classification
        if 'run_failure' in manifest and not diagnostics:
            return {}
        if _has_request_context_timeout(envelope.get('retry_report'), run_id):
            diagnostics[_CLI_REQUEST_CONTEXT_TIMEOUT_FIELD] = True
        return diagnostics
    except Exception:
        pass  # Optional observation must preserve the original CLI failure.
    return {}


def read_cli_run_failure_classification(output):
    """Return the allowlisted run failure classification or None."""
    return _read_cli_failure_diagnostics(output).get(_CLI_RUN_FAILURE_FIELD)


def alibaba(binary, snapshots, *, attempt_cap=None, attempt_deadline=None):
    stage, failure, cli_exit_code = 'preflight', None, None
    cli_failure_diagnostics = {}
    relay = server = thread = workspace = None
    first_halt = halt_seen = None

    def latch(reason):
        nonlocal first_halt
        if first_halt is None:
            first_halt = reason

    try:
        binary, digest = connection.checked_binary(binary)
        for name in ('config.json', 'rule.json'):
            if (Path.home() / '.opencodereview' / name).exists():
                raise ValueError()
        stage = 'relay_setup'
        relay = BoundedReviewRelay(live=True, api_key=os.environ['MIMO_API_KEY'],
                                   attempt_cap=attempt_cap, attempt_deadline=attempt_deadline)

        handler = review_handler(
            relay, request_limit=MAX_REQUEST_BYTES, timeout=30, latch=latch,
            content_length_first=True,
            error_body=b'{"error":{"message":"stopped; do not retry"}}')

        class Server(HTTPServer):
            def handle_error(self, *_args):
                # No background traceback containing request/exception text.
                latch('handler_error')
                relay.halted = True

        server = Server(('127.0.0.1', 0), handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        thread = worker
        stage = 'workspace_setup'
        workspace = tempfile.TemporaryDirectory(prefix='ocr-pr-')
        scratch = Path(workspace.name)
        repo = scratch / 'source'
        repo.mkdir()
        git(repo, 'init', '-q')
        for path, pair in snapshots.items():
            if pair[0] is not None:
                dest = repo / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(pair[0], encoding='utf-8')
        git(repo, 'add', '--all', '--force')
        git(repo, '-c', 'user.name=Review', '-c', 'user.email=review@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'Source baseline')
        for path, pair in snapshots.items():
            dest = repo / path
            if pair[1] is None:
                dest.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(pair[1], encoding='utf-8')
        git(repo, 'add', '--all', '--force')
        relay.diff_sizes = {
            path: ocr_local_replies.serialized(git(
                repo, 'diff', '--cached', '--no-ext-diff', '--no-textconv', '--no-renames', 'HEAD',
                '--', ':(literal)' + path).decode('utf-8'))
            for path, pair in snapshots.items() if pair[1] is not None}
        output = scratch / 'review.json'
        # Pinned v1.13.7 selection.go and rules/system_rules.go support this
        # include. --no-filter only disables comment post-filtering. Keep policy
        # outside target sources, without rule text or target-derived globs.
        rules = scratch / 'rules.json'
        rules.write_text(json.dumps({'include': ['**/*.md']}))
        # Only output tools: no model-directed filesystem/shell/search access.
        tools = scratch / 'tools.json'
        tools.write_text(json.dumps([
            {'name': 'task_done', 'plan_task': False, 'main_task': True,
             'definition': {'name': 'task_done', 'description': 'Finish review.',
                'parameters': {'type': 'object', 'properties': {
                    'state': {'type': 'string', 'enum': ['DONE', 'FAILED']}},
                    'required': ['state']}}},
            {'name': 'code_comment', 'plan_task': False, 'main_task': True,
             'definition': {'name': 'code_comment', 'description':
                'Report issues using exact newly added existing_code from the diff.',
                'parameters': {'type': 'object', 'properties': {'comments': {
                    'type': 'array', 'items': {'type': 'object', 'properties': {
                        k: {'type': 'string'} for k in
                        ('path', 'content', 'existing_code', 'category', 'severity')},
                        'required': ['path', 'content', 'existing_code', 'category', 'severity']}}},
                    'required': ['comments']}}}]))
        env = connection.child_environment(relay.token, server.server_port)
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT='0', GIT_ATTR_NOSYSTEM='1')
        stage = 'cli_execution'
        result = subprocess.run([str(binary), 'review', '--repo', str(repo),
            '--format', 'json', '--audience', 'agent', '--output', str(output),
            '--rule', str(rules), '--tools', str(tools), '--no-filter', '--effort', 'low',
            '--concurrency', '1', '--timeout', '1'],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=150, check=False)
        cli_exit_code = result.returncode
        stage = 'cli_exit_nonzero'
        if cli_exit_code:
            if type(cli_exit_code) is int and -255 <= cli_exit_code <= 255:
                cli_failure_diagnostics = _read_cli_failure_diagnostics(output)
            raise ValueError()
        stage = 'relay_halted'
        if relay.halted:
            halt_seen = 'post_cli'
            raise ValueError()
        stage = 'no_completed_response'
        if not relay.completed:
            raise ValueError()
        stage = 'output_missing'
        if not output.is_file():
            raise ValueError()
        stage = 'output_oversized'
        if output.stat().st_size > 262144:
            raise ValueError()
        stage = 'output_read'
        raw = output.read_text()
        stage = 'output_parse'
        data = json.loads(raw)
        stage = 'output_status'
        if data.get('status') not in ('success', 'complete'):
            raise ValueError()
        stage = 'output_warnings'
        if data.get('warnings'):
            raise ValueError()
        stage = 'output_model'
        if data.get('llm', {}).get('model') != connection.MODEL:
            raise ValueError()
        stage = 'output_coverage'
        if data.get('summary', {}).get('files_reviewed') != len(snapshots):
            raise ValueError()
        stage = 'findings_validation'
        findings = validate_findings(data.get('comments'), snapshots)
    except subprocess.TimeoutExpired:
        failure = 'cli_timeout' if stage == 'cli_execution' else stage
    except OSError:
        failure = 'cli_launch' if stage == 'cli_execution' else stage
    except Exception:
        failure = stage
    finally:
        # Preserve the primary failure and try every cleanup. Sample counters
        # only after the relay settles; an unsettled worker has unknown counts.
        cleanups = []
        if thread is not None:
            cleanups.append(server.shutdown)
        if server is not None:
            cleanups.append(server.server_close)
        if thread is not None:
            cleanups.append(lambda: thread.join(timeout=31))
        if workspace is not None:
            cleanups.append(workspace.cleanup)
        for close in cleanups:
            try:
                close()
            except Exception:
                failure = failure or 'cleanup'
        try:
            settled = thread is None or not thread.is_alive()
        except Exception:
            settled = False
        if not settled:
            failure = failure or 'cleanup'
        elif relay is not None and relay.halted:
            if halt_seen is None:
                halt_seen = 'settled_cleanup'
            failure = failure or 'relay_halted'
    if failure:
        error = LaneError('alibaba', failure, relay if settled else None, cli_exit_code,
                          first_halt_reason=first_halt if settled else None,
                          halt_observation=halt_seen if settled else None)
        if cli_failure_diagnostics:
            error.diagnostics = safe_diagnostics(error.lane, {
                **error.diagnostics, **cli_failure_diagnostics})
        raise error from None
    stats = relay_diagnostics('alibaba', 'internal', relay, cli_exit_code)
    return {'findings': findings, 'unresolved': [], 'binary_sha256': digest,
            'local_replies': relay.local_replies,
            **review_providers.reviewer('alibaba', connection.MODEL),
            **{key: value for key, value in stats.items() if key != 'failure_stage'}}


def read_guidance():
    skill = ROOT / '.agents/skills/security-audit'
    names = ['SKILL.md', 'ATTACK-CLASSES.md', 'VALIDATION-AND-REPORTING.md']
    return names, '\n'.join((skill / name).read_text() for name in names)


def require_guidance_fits(diff, snapshots):
    """Escaping can grow source sevenfold; learn that before paying the other lane."""
    body = build_guidance_body(diff, snapshots, read_guidance()[1])
    if len(body) > MAX_GUIDANCE_REQUEST_BYTES:
        raise ValueError('security request exceeds budget')


def cloudflare(diff, snapshots, *, attempt_cap=None, attempt_deadline=None):
    stage, relay = 'preflight', None
    try:
        revision = dual_review.verify_skill()
        names, guidance = read_guidance()
        stage = 'request_setup'
        body = build_guidance_body(diff, snapshots, guidance)
        # Separate source-only request; reserve before HTTP, including failure.
        relay = BoundedGuidanceSender(live=True, api_key=os.environ['OPENAI_API_KEY'],
                                      attempt_cap=attempt_cap, attempt_deadline=attempt_deadline)
        stage = 'request_http'
        raw = relay._forward(body)
        stage = 'response_parse'
        observe_response_reason('cloudflare', relay, raw)
        if len(raw) > connection.MAX_RESPONSE_BYTES:
            raise ValueError()
        data = json.loads(raw)
        stage = 'response_validation'
        relay.usage = safe_usage(data.get('usage'), 1)
        identity = review_providers.reviewer('cloudflare', data.get('model'))
        if len(data.get('choices', [])) != 1:
            raise ValueError()
        choice = data['choices'][0]
        message = choice['message']
        if (choice.get('finish_reason') != 'stop' or message.get('tool_calls')
                or message.get('refusal')):
            raise ValueError()
        relay.completed = 1
        stage = 'report_parse'
        report = json.loads(message['content'])
        stage = 'findings_validation'
        validate_findings(report.get('findings'), snapshots)
        stage = 'report_validation'
        if (not isinstance(report.get('unresolved'), list)
                or not all(isinstance(s, str) for s in report['unresolved'])):
            raise ValueError()
        stats = relay_diagnostics('cloudflare', 'internal', relay)
        return {'findings': report['findings'], 'unresolved': report['unresolved'],
                'skill_revision': revision, 'companions': names, **identity,
                **{key: value for key, value in stats.items() if key != 'failure_stage'}}
    except Exception:
        if relay is not None:
            relay.halted = True
    raise LaneError('cloudflare', stage, relay) from None


def api(method, path, payload=None):
    conn = http.client.HTTPSConnection('api.github.com', timeout=30)
    try:
        conn.request(method, path, None if payload is None else json.dumps(payload), {
            'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
            'User-Agent': 'automatic-dual-review', 'Accept': 'application/vnd.github+json',
            'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2022-11-28'})
        response = conn.getresponse()
        if response.status not in (200, 201):
            raise ValueError('GitHub operation failed; reconcile before retry')
        return json.loads(response.read(4_000_000))
    finally:
        conn.close()


def reserve(repository, base, head):
    prefix = '/repos/' + repository
    identity = base + ':' + head
    rows = review_admission.receipts(api, repository, head)
    if any(r.get('external_id') == identity for r in rows):
        raise ValueError('already reserved; inspect previous run, no replay')
    check_id = api('POST', prefix + '/check-runs', {'name': review_admission.RECEIPT,
        'head_sha': head, 'external_id': identity, 'status': 'in_progress',
        'output': {'title': 'Two reviews reserved',
                   'summary': 'Unknown outcomes are not retried automatically.'}})['id']
    if type(check_id) is not int:
        raise ValueError('reservation outcome unknown; do not spend')
    review_admission.require_readback(
        api('GET', prefix + '/check-runs/' + str(check_id)), identity, head, check_id)
    return check_id


def require_current(repository, number, base, head):
    review_admission.require_eligible(
        api('GET', '/repos/' + repository + '/pulls/' + str(number)), repository, base, head)
    review_admission.require_base_tip(api, repository, base)


def save(path, value):
    """Replace atomically: an interrupted run leaves the previous or the new file."""
    partial = path.with_name(path.name + '.partial')
    partial.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(partial, path)


def publish():
    """Complete the Check, in a later step that runs only once the receipt is uploaded."""
    path = Path(os.environ['RUNNER_TEMP']) / 'dual-review-publish.json'
    if not path.exists():
        return  # Nothing was reserved, or the outcome is unknown: the Check stays open.
    row = json.loads(path.read_bytes())
    title, conclusion = row['title'], row['conclusion']
    try:
        require_current(row['repository'], row['number'], row['base'], row['head'])
    except Exception:
        title, conclusion = 'STALE', 'failure'  # Moved, closed, retargeted or unreadable.
    api('PATCH', '/repos/' + row['repository'] + '/check-runs/' + str(row['check_id']), {
        'status': 'completed', 'conclusion': conclusion,
        'output': {'title': title, 'summary': row['summary']}})
    if conclusion == 'failure':
        raise ValueError('review incomplete')


def current_signal():
    review_admission.require_first_attempt(os.environ)
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    return review_trigger.resolve(api, event, os.environ['GITHUB_REPOSITORY'],
                                  os.environ['GITHUB_EVENT_NAME'])


def main():
    run_review(current_signal(), os.environ['GITHUB_REPOSITORY'])


def run_review(pr, repository):
    if (not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)
            or pr['base']['repo']['full_name'] != repository or pr['base']['ref'] != 'main'):
        raise ValueError('unsupported repository or base')
    base, head = pr['base']['sha'], pr['head']['sha']
    if any(not re.fullmatch('[0-9a-f]{40}', sha) for sha in (base, head)):
        raise ValueError('invalid SHA')
    number = pr['number']
    if type(number) is not int:
        raise ValueError('invalid pull request number')

    output = Path(os.environ['RUNNER_TEMP']) / 'dual-review-results'
    output.mkdir(mode=0o700, exist_ok=False)
    report = {'schema_version': '1.0', 'base_tip_sha': base, 'head_sha': head,
              'merge_authorized': False, 'review_quality_accepted': False,
              'independence': review_providers.INDEPENDENCE, 'status': 'PREFLIGHT_REJECTED', 'lanes': {}}
    try:
        review_admission.require_first_attempt(os.environ)
        review_admission.require_eligible(pr, repository, base, head)
        dual_review.verify_skill()
        if not review_providers.keys_present(os.environ):
            raise ValueError('configure Actions MIMO_API_KEY and OPENAI_API_KEY secrets')
        git(ROOT, 'fetch', '--no-tags', 'origin', base, head)
        binding, diff, snapshots = collect(ROOT, base, head)
        report.update(binding)
        require_guidance_fits(diff, snapshots)
        require_current(repository, number, base, head)
        day = review_admission.require_day(datetime.now(timezone.utc))
        review_admission.require_daily_budget(api, repository, day)
        # Eligibility comes first; an attempted reservation may have persisted
        # even if its response is lost. Never continue or replay on failure.
        report['status'] = 'RESERVATION_FAILED_OR_UNKNOWN'
        check_id = reserve(repository, base, head)
        review_admission.claim_slot(api, repository, day, base + ':' + head)
        report['status'] = 'INCOMPLETE'
        for lane in ('alibaba', 'cloudflare'):
            try:
                require_current(repository, number, base, head)
                review_admission.require_same_day(datetime.now(timezone.utc), day)
            except Exception:
                report['lanes'][lane] = {'status': 'NOT_STARTED', **binding}
                continue  # Never spend on a pull request that moved or cannot be re-read.
            end = time.monotonic() + LANE_SECONDS[lane]
            report['lanes'][lane] = {'status': 'OUTCOME_UNKNOWN', **binding}
            save(output / 'receipt.json', report)
            try:
                result = supervise(lane, lambda: (
                    alibaba(Path(os.environ['OCR_BINARY']), snapshots,
                            attempt_deadline=end - LANE_GRACE) if lane == 'alibaba'
                    else cloudflare(diff, snapshots, attempt_deadline=end - LANE_GRACE)), end)
                report['lanes'][lane] = {**binding, **result, 'status': 'completed',
                    'scope': 'diff-only', 'reviewer_id': lane + '-source-review'}
            except LaneError as exc:
                report['lanes'][lane]['status'] = 'FAILED_OR_UNKNOWN'
                report['lanes'][lane]['diagnostics'] = safe_diagnostics(
                    lane, exc.diagnostics if exc.lane == lane else None)
            except Exception:
                report['lanes'][lane]['status'] = 'FAILED_OR_UNKNOWN'
                report['lanes'][lane]['diagnostics'] = safe_diagnostics(lane)
        completed = all(r['status'] == 'completed' for r in report['lanes'].values())
        count = sum(len(r.get('findings', [])) for r in report['lanes'].values())
        gaps = sum(len(r.get('unresolved', [])) for r in report['lanes'].values())
        try:
            require_current(repository, number, base, head)
            stale = False
        except Exception:
            stale = True  # Moved, closed, retargeted or unreadable: never a success.
        report['status'] = 'STALE' if stale else 'BOTH_RECORDED_NOT_ACCEPTED' if completed else 'INCOMPLETE'
        conclusion = receipt_conclusion(
            stale=stale, complete=completed, findings=count, gaps=gaps)
        save(output / 'receipt.json', report)
        save(Path(os.environ['RUNNER_TEMP']) / 'dual-review-publish.json', {
            'repository': repository, 'number': number, 'base': base, 'head': head,
            'check_id': check_id, 'conclusion': conclusion, 'title': report['status'], 'summary':
            f'Findings: {count}; validation gaps: {gaps}. Read the receipt artifact. Point-in-time '
            'evidence for this base and head. Partial source-only coverage; builder independence '
            'not checked; human review required. No merge authorization.'})
        if stale or not completed:
            raise ValueError('review incomplete')
    finally:
        save(output / 'receipt.json', report)


def entry(argv):
    if argv == ['publish']:
        publish()
    elif argv == ['verify-signal']:
        current_signal()
    elif not argv:
        main()
    else:
        raise ValueError('unknown entry point')


if __name__ == '__main__':
    try:
        entry(sys.argv[1:])
    except Exception:
        print('Review blocked or outcome unknown. Inspect receipt/check; do not blindly rerun.')
        raise SystemExit(1)
