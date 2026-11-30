"""Run one review lane in a worker that is killed, with its children, at a deadline.

Socket and process timeouts inside a lane cannot bound DNS, setup or cleanup.
Killing the worker also ends its loopback relay, so nothing can be sent afterwards.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import signal
import threading
import time

from ocr_review_diagnostics import LaneError
from review_providers import REVIEWERS

MAX_RESULT_BYTES = 4_000_000


def _work(sender, lane, call):
    os.setsid()
    # The worker needs its own provider key only: no GitHub token, no other key.
    os.environ.pop('GH_TOKEN', None)
    for other, row in REVIEWERS.items():
        if other != lane:
            os.environ.pop(row['key'], None)
    try:
        record = {'result': call()}
    except LaneError as exc:
        record = {'error': exc.diagnostics if exc.lane == lane else None}
    except Exception:
        record = {'error': None}
    try:
        data = json.dumps(record).encode()
        if len(data) <= MAX_RESULT_BYTES:
            sender.send_bytes(data)
    except Exception:
        pass
    finally:
        sender.close()


def _kill(process):
    for stop in (lambda: os.killpg(process.pid, signal.SIGKILL), process.kill):
        try:
            stop()
        except Exception:
            pass  # Already gone, or killed before it became a group leader.


def supervise(lane, call, end):
    """Return the lane result, or raise. The worker group is dead when this returns."""
    context = multiprocessing.get_context('fork')
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_work, args=(sender, lane, call))
    process.start()
    sender.close()
    # Killing the writer also ends a read of a partly written result.
    timer = threading.Timer(max(0.0, end - time.monotonic()), _kill, (process,))
    timer.daemon = True
    timer.start()
    try:
        record = json.loads(receiver.recv_bytes(MAX_RESULT_BYTES))
    except Exception:
        record = None
    finally:
        timer.cancel()
        timer.join()
        _kill(process)  # The unreaped PID cannot have been reused yet.
        process.join()
        receiver.close()
    if type(record) is not dict or type(record.get('result')) is not dict:
        error = LaneError(lane, 'lane_worker')
        if type(record) is dict and type(record.get('error')) is dict:
            error.diagnostics = record['error']
        raise error
    return record['result']
