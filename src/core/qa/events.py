"""Bounded JSONL reports use an allowlist, never unrestricted candidate output."""
from datetime import datetime, timezone
import json
import re

CONTROLS = {'cpu', 'memory', 'disk', 'processes', 'lease', 'mounts', 'network', 'brokerGrants', 'rootless'}
STATUSES = {'requested', 'enforced', 'unknown', 'unsupported', 'denied'}
EVENTS = {'preflight', 'isolation.check', 'access.check', 'run.started', 'run.finished', 'cleanup', 'image.proof'}


def require_controls(mandatory, controls):
    for control in mandatory:
        if controls.get(control, {}).get('status') != 'enforced':
            raise ValueError('unverified-' + control)


def _token(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', value) else 'redacted'


def _controls(value):
    result = {}
    for key in CONTROLS & value.keys():
        item = value[key]
        if not isinstance(item, dict):
            continue
        result[key] = {'status': item.get('status') if item.get('status') in STATUSES else 'unknown'}
        for field in ('requested', 'observed'):
            data = item.get(field)
            if isinstance(data, (int, float)) and not isinstance(data, bool) and 0 <= data <= 2**60:
                result[key][field] = data
            elif isinstance(data, str):
                result[key][field] = _token(data)
    return result


class Reporter:
    def __init__(self, output, run_id, budget=65536):
        self.output, self.run_id, self.budget, self.written = output, _token(run_id), budget, 0

    def emit(self, event, **fields):
        if event not in EVENTS:
            raise ValueError('invalid-event')
        value = dict(schemaVersion=1, runId=self.run_id, event=event,
                     timestamp=datetime.now(timezone.utc).isoformat(), component='outer-supervisor')
        for key in ('decision', 'reason', 'operation', 'resource', 'provider', 'providerVersion', 'status'):
            if key in fields:
                value[key] = _token(fields[key])
        if isinstance(fields.get('controls'), dict):
            value['controls'] = _controls(fields['controls'])
        encoded = json.dumps(value, allow_nan=False, separators=(',', ':')) + '\n'
        size = len(encoded.encode('utf-8'))
        if self.written + size > self.budget:
            return False
        self.output.write(encoded)
        self.output.flush()
        self.written += size
        return True
