"""OCR failure diagnostics projection and safe CLI failure report reader."""
from __future__ import annotations
import hashlib
import json
import os
import stat

import ocr_mimo_connection as connection
from ocr_review_diagnostics import safe_diagnostics as _base_safe_diagnostics

_MAX_FAILURE_OUTPUT_BYTES = 262144
_CLI_RUN_FAILURE_FIELD = 'cli_run_failure_classification'
_CLI_REQUEST_CONTEXT_TIMEOUT_FIELD = 'cli_request_context_timeout'
CLI_RUN_FAILURE_CLASSIFICATIONS = frozenset((
    'input', 'configuration', 'timeout', 'cancelled', 'budget', 'internal', 'unknown'))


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
