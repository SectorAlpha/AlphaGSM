"""Temporary metadata-only RCON tracing for an isolated GitHub investigation."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time

_root = os.environ.get("ALPHAGSM_RCON_TRACE_DIR")
_source = os.environ.get("ALPHAGSM_DIAGNOSTIC_QUERY_PATH")
_functions = {"_source_rcon_command_once", "remaining_time", "recv_exact", "recv_packet"}
_handle = None
_count = 0
_limit = 25000


def _emit(record):
    global _handle, _count
    if _count > _limit:
        return
    try:
        if _handle is None:
            directory = Path(_root)
            directory.mkdir(parents=True, exist_ok=True)
            _handle = (directory / (str(os.getpid()) + ".jsonl")).open("a", encoding="utf-8", buffering=1)
            _handle.write(json.dumps({"event": "trace_start", "pid": os.getpid(),
                                      "command_id": int(os.environ.get("ALPHAGSM_TRACE_COMMAND_ID", "0")),
                                      "source_sha256": hashlib.sha256(Path(_source).read_bytes()).hexdigest(),
                                      "record_limit": _limit}) + "\n")
        if _count == _limit:
            record = {"event": "trace_limit_reached"}
        record.update(pid=os.getpid(), monotonic=time.monotonic(), wall_time=time.time())
        _handle.write(json.dumps(record, sort_keys=True) + "\n")
        _count += 1
    except OSError:
        # The post-run guard detects missing/incomplete traces separately.
        pass


def _trace(frame, event, _arg):
    # Never inspect frame locals, exception values, arguments or return values.
    if frame.f_code.co_filename != _source or frame.f_code.co_name not in _functions:
        return None
    parent = frame
    while parent is not None and parent.f_code.co_name != "_source_rcon_command_once":
        parent = parent.f_back
    if parent is None:
        return None
    _emit({"event": event, "function": frame.f_code.co_name, "line": frame.f_lineno,
           "caller_line": frame.f_back.f_lineno if frame.f_back else None})
    return _trace


if _root and _source:
    sys.settrace(_trace)
