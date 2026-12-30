#!/usr/bin/env python3
"""Trusted PR controller. Never execute PR code.

No automatic API retries, with one exception: reading back the receipt Check this run just
created is repeated once, by the same ID, after a timeout or an HTTP 404 (1 second delay for
the 404 only). Writes and provider calls are never repeated.
"""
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
import subprocess
import sys
import tempfile
import threading
import time

import bounded_review
import dual_review
import ocr_local_replies
import ocr_mimo_connection as connection
from ocr_mimo_review import MAX_CALLS, ReviewRelay
from ocr_review_diagnostics import (
    LaneError, observe_response_reason, relay_diagnostics, safe_usage)
from ocr_failure_diagnostics import (  # noqa: F401
    CLI_RUN_FAILURE_CLASSIFICATIONS, _has_request_context_timeout, _output_stamp,
    _read_cli_failure_diagnostics, _reject_json_constant, _unique_json_object,
    read_cli_run_failure_classification, safe_diagnostics)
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


class BoundedReviewRelay(ReviewRelay):
    def __init__(self, *, attempt_cap=None, attempt_deadline=None, **kwargs):
        super().__init__(**kwargs)
        self.attempt_deadline = attempt_deadline
        self.stop_reason = None
        self.attempt_cap = effective_attempt_cap(attempt_cap, MAX_LANE_CALLS)
        self.payload_budget = PayloadBudget(self.attempt_cap)
        # Serialized diff size per file; empty forwards all.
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
            return None  # Base exchange decides unusual cases.
        if text is None:
            return None
        self.local_replies += 1
        return ocr_local_replies.completion(connection.MODEL, text)

    def exchange(self, raw, authorization, path):
        # Stop before the base exchange counts an HTTP attempt.
        # Inherited eight-call ceiling and request/model gates still apply.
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
        # Override CLI thinking settings at the final sender.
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
        # Check raw response before the smaller rebuilt reply.
        if len(response) > connection.MAX_RESPONSE_BYTES:
            self.halted = True
            self.response_reason = 'malformed_response'
            raise connection.ProbeError('response exceeds byte ceiling')
        # Observe failure before base validation replaces it.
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


def collect(repo, base, head, *, bounded=False):
    """Inspect Git blobs, not a PR checkout. Reject unsupported/oversized inputs.

    The strict default returns whole before/after snapshots. Both active routes pass
    bounded=True and get a bounded_review.Source, which never holds a whole large file.
    """
    if bounded:
        source = bounded_review.collect_source(git, repo, base, head)
        return source.binding, source.diff, source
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


def prepare_review(repo, base, head, *, seconds=None):
    """(binding, diff, plan) for both entry points, or an error before any provider call.

    Failure here is final for this run: there is no other route to fall back to.
    """
    seconds = LANE_SECONDS if seconds is None else seconds
    binding, diff, source = collect(repo, base, head, bounded=True)
    paths = list(source)
    bounded_review.check_paths(paths)
    rules = bounded_review.resolve_rules(Path(os.environ['OCR_BINARY']), paths)
    return binding, diff, bounded_review.plan_review(source, rules, read_guidance()[1], {
        lane: {'attempts': attempts, 'seconds': seconds[lane] - LANE_GRACE}
        for lane, attempts in (('alibaba', MAX_LANE_CALLS), ('cloudflare', 1))})


def planned_alibaba(binary, plan, *, attempt_cap=None, attempt_deadline=None):
    """Send exactly the prepared batches, one attempt each. No CLI agent loop, no tools."""
    stage, relay, coverage_reason = 'preflight', None, None
    try:
        _binary, digest = connection.checked_binary(binary)  # It supplied the rules.
        stage = 'relay_setup'
        relay = BoundedReviewRelay(live=True, api_key=os.environ['MIMO_API_KEY'],
                                   attempt_cap=attempt_cap, attempt_deadline=attempt_deadline)
        stage = 'preflight'
        try:
            plan.require_fits('alibaba', attempts=relay.attempt_cap, seconds=(
                None if attempt_deadline is None else attempt_deadline - time.monotonic()))
        except BudgetExceeded as exc:
            relay.stop_reason = exc.reason
            raise
        replies = []
        for batch in plan.batches:
            stage = 'relay_halted'
            raw = relay.exchange(batch.body, 'Bearer ' + relay.token, '/v1/chat/completions')
            stage = 'output_coverage'
            bounded_review.accept_reply(batch, raw)  # Stop before paying for the next batch.
            replies.append(raw)
        report = bounded_review.accept_replies(plan, replies)
        stats = relay_diagnostics('alibaba', 'internal', relay)
        return {**report, 'review_mode': bounded_review.MODE, 'binary_sha256': digest,
                **review_providers.reviewer('alibaba', connection.MODEL),
                **{key: value for key, value in stats.items() if key != 'failure_stage'}}
    except Exception as exc:
        if relay is not None:
            relay.halted = True
        if stage == 'output_coverage' and type(exc) is bounded_review.CoverageError:
            coverage_reason = exc.reason
    error = LaneError('alibaba', stage, relay)
    if coverage_reason is not None:
        error.diagnostics = safe_diagnostics(error.lane, {
            **error.diagnostics, 'coverage_reason': coverage_reason})
    raise error from None


def alibaba(binary, snapshots, *, attempt_cap=None, attempt_deadline=None):
    """Review a prepared plan. Whole snapshots still get the earlier CLI agent loop, kept
    for compatibility only: prepare_review, which both entry points use, returns a plan."""
    if isinstance(snapshots, bounded_review.Plan):
        return planned_alibaba(binary, snapshots, attempt_cap=attempt_cap,
                               attempt_deadline=attempt_deadline)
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
    plan = snapshots if isinstance(snapshots, bounded_review.Plan) else None
    try:
        revision = dual_review.verify_skill()
        names, guidance = read_guidance()
        stage = 'request_setup'
        if plan is None:
            body = build_guidance_body(diff, snapshots, guidance)
        elif diff == plan.diff:
            body = plan.security_body
        else:
            raise ValueError()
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
        if plan is None:
            findings = validate_findings(report.get('findings'), snapshots)
        else:
            findings = bounded_review.check_findings(report.get('findings'), plan.lines)
        stage = 'report_validation'
        if (not isinstance(report.get('unresolved'), list)
                or not all(isinstance(s, str) for s in report['unresolved'])):
            raise ValueError()
        stats = relay_diagnostics('cloudflare', 'internal', relay)
        return {'findings': findings, 'unresolved': report['unresolved'],
                'skill_revision': revision, 'companions': names, **identity,
                **({} if plan is None else {'review_mode': bounded_review.MODE}),
                **{key: value for key, value in stats.items() if key != 'failure_stage'}}
    except Exception:
        if relay is not None:
            relay.halted = True
    raise LaneError('cloudflare', stage, relay) from None


class GitHubHTTPError(ValueError):
    """An unexpected HTTP status. Holds the number only, never the reply, path or headers."""

    def __init__(self, status):
        super().__init__('GitHub operation failed; reconcile before retry')
        self.status = status if type(status) is int else None


def api(method, path, payload=None):
    conn = http.client.HTTPSConnection('api.github.com', timeout=30)
    try:
        conn.request(method, path, None if payload is None else json.dumps(payload), {
            'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
            'User-Agent': 'automatic-dual-review', 'Accept': 'application/vnd.github+json',
            'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2022-11-28'})
        response = conn.getresponse()
        if response.status not in (200, 201):
            raise GitHubHTTPError(response.status)
        return json.loads(response.read(4_000_000))
    finally:
        conn.close()


class ReceiptReadbackFailed(review_admission.ReservationFailed):
    """Carries only an attempt count and fixed reason codes, never exception or reply text."""

    def __init__(self, attempts, first, reason):
        super().__init__('receipt_readback')
        self.detail = {'attempts': attempts, **({'first': first} if attempts == 2 else {}),
                       'reason': reason}


def fetch_failure_reason(exc):
    """A fixed code from the exception's type. Order matters: several are subclasses."""
    if isinstance(exc, GitHubHTTPError):
        if type(exc.status) is int and 500 <= exc.status <= 599:
            return 'http_5xx'
        return {401: 'http_401', 403: 'http_403', 404: 'http_404',
                429: 'http_429'}.get(exc.status, 'http_other')
    if isinstance(exc, TimeoutError):
        return 'timeout'
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return 'transport'
    return 'invalid_response' if isinstance(exc, ValueError) else 'unexpected'


def read_created_receipt(repository, check_id, identity, head):
    """Read and verify one Check by its known id, at most twice in total.

    Only a timeout, or a 404 for the id GitHub just returned, allows the second read.
    A reply that differs from the reservation is never read again.
    """
    path = '/repos/' + repository + '/check-runs/' + str(check_id)
    attempts, first, fetched = 1, None, False
    try:
        try:
            row = api('GET', path)
        except (TimeoutError, GitHubHTTPError) as exc:
            first = fetch_failure_reason(exc)
            if first not in ('timeout', 'http_404'):
                raise
            if first == 'http_404':
                time.sleep(1)
            attempts = 2
            row = api('GET', path)
        fetched = True
        review_admission.require_readback(row, identity, head, check_id)
    except Exception as exc:
        reason = 'mismatch' if fetched else fetch_failure_reason(exc)
        raise ReceiptReadbackFailed(attempts, first, reason) from None


def reserve(repository, base, head):
    prefix = '/repos/' + repository
    identity = base + ':' + head
    with review_admission.reservation_step('receipt_lookup'):
        rows = review_admission.receipts(api, repository, head)
        if any(r.get('external_id') == identity for r in rows):
            raise ValueError('already reserved; inspect previous run, no replay')
    with review_admission.reservation_step('receipt_create'):
        check_id = api('POST', prefix + '/check-runs', {'name': review_admission.RECEIPT,
            'head_sha': head, 'external_id': identity, 'status': 'in_progress',
            'output': {'title': 'Two reviews reserved',
                       'summary': 'Unknown outcomes are not retried automatically.'}})['id']
        if type(check_id) is not int:
            raise ValueError('reservation outcome unknown; do not spend')
    read_created_receipt(repository, check_id, identity, head)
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


def current_signal(*, verifying=False):
    """Only verify-signal may recover a missing association; main reuses what it pinned."""
    review_admission.require_first_attempt(os.environ)
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    pin = Path(os.environ['RUNNER_TEMP']) / 'dual-review-signal.json'
    try:
        pr = review_trigger.resolve(
            api, event, os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_EVENT_NAME'],
            review_trigger.recover if verifying
            else lambda _api, run, _repository: review_trigger.pinned(pin, run))
        if verifying and event['workflow_run']['pull_requests'] == []:
            review_trigger.save_pin(pin, event['workflow_run'], pr)
        return pr
    except review_trigger.SignalUnbound:
        print('Review not started: signal_unbound')
        raise
    except review_trigger.PullRequestClosed:
        print('Review not started: pr_closed')
        raise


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
        try:
            binding, diff, plan = prepare_review(ROOT, base, head)
        except review_admission.SourceRejected as exc:
            if review_admission.source_reason(exc) == 'control_path':
                report.update(source_reason='control_path',
                              next_action='separate_independent_review')
            raise
        report.update(binding, review_mode=bounded_review.MODE, source_manifest=plan.manifest)
        require_current(repository, number, base, head)
        day = review_admission.require_day(datetime.now(timezone.utc))
        review_admission.require_daily_budget(api, repository, day)
        # Eligibility comes first; an attempted reservation may have persisted
        # even if its response is lost. Never continue or replay on failure.
        report['status'] = 'RESERVATION_FAILED_OR_UNKNOWN'
        try:
            check_id = reserve(repository, base, head)
            review_admission.claim_slot(api, repository, day, base + ':' + head)
        except review_admission.ReservationFailed as exc:
            report['reservation_stage'] = exc.stage  # A fixed code, never exception text.
            if isinstance(exc, ReceiptReadbackFailed):
                report['receipt_readback'] = exc.detail
            raise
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
                    alibaba(Path(os.environ['OCR_BINARY']), plan,
                            attempt_deadline=end - LANE_GRACE) if lane == 'alibaba'
                    else cloudflare(diff, plan, attempt_deadline=end - LANE_GRACE)), end)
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
        current_signal(verifying=True)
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
