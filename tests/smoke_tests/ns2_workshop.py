"""Live NS2 native map origin evidence, using the engine's web API."""

import argparse
import json
import subprocess
import sys
import time
import uuid
from urllib.parse import urlencode
from urllib.request import (Request, HTTPPasswordMgrWithDefaultRealm,
                            HTTPDigestAuthHandler, HTTPBasicAuthHandler, build_opener)


def assert_map_origin(payload, map_name, item_id):
    """Match an engine-resolved map to its exact published Workshop ID."""
    assert isinstance(payload, list), 'NS2 engine map list is not an array'
    for entry in payload:
        if not isinstance(entry, dict) or entry.get('name', '').lower() != map_name.lower():
            continue
        value = entry.get('modId')
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value == int(item_id):
            return
        if isinstance(value, str):
            try:
                radix = 10 if value.isdecimal() else 16
                if int(value.removeprefix('0x'), radix) == int(item_id):
                    return
            except ValueError:
                pass
    raise AssertionError(f'NS2 engine map {map_name} is not attributed to Workshop item {item_id}')


def _request_engine(host, port, user, password, actions):
    base = f'http://{host}:{int(port)}/'
    credentials = HTTPPasswordMgrWithDefaultRealm()
    credentials.add_password(None, base, user, password)
    opener = build_opener(HTTPDigestAuthHandler(credentials), HTTPBasicAuthHandler(credentials))
    request = Request(f'{base}?{urlencode(actions)}', headers={'Cache-Control': 'no-cache'})
    with opener.open(request, timeout=10) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('NS2 native map API exceeded size limit')
    return json.loads(raw)


def managed_container_name(env, server_name):
    """Resolve a managed Docker name, or None for a process server."""
    code = ('import sys; from server import Server; import server.runtime as runtime; '
            'metadata=runtime.resolve_runtime_metadata(Server(sys.argv[1])); '
            'print(metadata["container_name"] if metadata["runtime"]=="docker" else "")')
    result = subprocess.run([sys.executable, '-c', code, server_name], env=env,
                            check=True, capture_output=True, text=True, timeout=15)
    name = result.stdout.strip()
    if not name:
        return None
    if any(character.isspace() for character in name):
        raise ValueError('AlphaGSM did not resolve a single managed container name')
    return name


def _probe_context(observation):
    """Build a call-local safe identity; never pass the recorder or credentials."""
    if not isinstance(observation, dict):
        return None
    recorder = observation.get('recorder')
    if not getattr(recorder, 'enabled', False):
        return None
    phase, attempt, remaining = (observation.get(key) for key in ('phase', 'attempt', 'remaining'))
    import math

    if (phase not in ('maplist', 'change_map', 'finalorigin') or type(attempt) is not int or attempt < 1
            or type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 0):
        return None
    return dict(recorder.expected(), stream='ns2-engine-http', probe_id=uuid.uuid4().hex,
                phase=phase, attempt=attempt, remaining_seconds=remaining)


def _consume_child_metadata(stderr, observation, context, docker_exit):
    """No arbitrary child text, mixed output, or unexpected field survives."""
    if context is None or not isinstance(stderr, str) or len(stderr.encode()) > 16384:
        return
    prefix = 'NS2_ENGINE_HTTP_META '
    if len(stderr.splitlines()) != 1 or not stderr.startswith(prefix):
        return
    try:
        from tests.integration_tests.runtime_diagnostics import validate_ns2_child_record, _parse_safe_json

        row = _parse_safe_json(stderr[len(prefix):])
        recorder = observation['recorder']
        row = validate_ns2_child_record(row, expected=recorder.expected())
        if (row is None or row['docker_exit'] != docker_exit
                or any(row[key] != context[key] for key in ('probe_id', 'phase', 'attempt'))):
            return
        return recorder.record(row['phase'], row['outcome'], probe_id=row['probe_id'], attempt=row['attempt'],
                               elapsed=row['elapsed_seconds'], remaining=row['remaining_seconds'],
                               http_status=row['http_status'], docker_exit=docker_exit,
                               exception_category=row['exception_category'], map_matches=row['map_matches'],
                               item_matches=row['item_matches'])
    except (ValueError, TypeError, KeyError, ImportError):
        return


def _request_container_engine(container_name, port, user, password, actions, *, observation=None):
    """Use the image's Python for authenticated native loopback HTTP, without publishing admin."""
    code = '''import json, sys, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (Request, HTTPPasswordMgrWithDefaultRealm,
    HTTPDigestAuthHandler, HTTPBasicAuthHandler, ProxyHandler, build_opener)
parameters = json.load(sys.stdin)
port, user, password, actions = parameters[:4]
context = parameters[4] if len(parameters) == 5 else None
base = f'http://127.0.0.1:{int(port)}/'
credentials = HTTPPasswordMgrWithDefaultRealm()
credentials.add_password(None, base, user, password)
opener = build_opener(ProxyHandler({}), HTTPDigestAuthHandler(credentials), HTTPBasicAuthHandler(credentials))
request = Request(f'{base}?{urlencode(actions)}', headers={'Cache-Control': 'no-cache'})
started = time.monotonic()
status, category, outcome, result = None, None, 'succeeded', None
try:
    with opener.open(request, timeout=10) as response:
        status = response.status
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('NS2 native map API exceeded size limit')
    result = json.loads(raw)
except HTTPError as exc:
    if context is None: raise
    status, category, outcome = exc.code, 'http', 'failed'
except (OSError, URLError):
    if context is None: raise
    category, outcome = 'transport', 'failed'
except (ValueError, UnicodeError):
    if context is None: raise
    category, outcome = 'decode', 'failed'
if context is not None:
    elapsed = max(0.0, time.monotonic() - started)
    row = dict(context, outcome=outcome, exception_category=category, http_status=status,
               docker_exit=0 if outcome=='succeeded' else 1, elapsed_seconds=elapsed,
               remaining_seconds=max(0.0, context['remaining_seconds'] - elapsed),
               map_matches=None, item_matches=None)
    sys.stderr.write('NS2_ENGINE_HTTP_META ' + json.dumps(row, allow_nan=False) + '\\n')
    if outcome != 'succeeded': sys.exit(1)
print(json.dumps(result))
'''
    context = _probe_context(observation)
    inputs = [port, user, password, actions]
    if context is not None:
        inputs.append(context)
    try:
        result = subprocess.run(['docker', 'exec', '-i', container_name, 'python3', '-c', code],
                                input=json.dumps(inputs),
                                check=True, capture_output=True, text=True, timeout=20)
    except subprocess.CalledProcessError as exc:
        accepted = _consume_child_metadata(exc.stderr, observation, context, exc.returncode)
        if accepted is not None:
            # The marker belongs to this exception/call, not a phase-wide last
            # event. A later malformed child still needs its own fallback.
            exc._alphagsm_ns2_probe = (observation['recorder'], accepted['phase'], accepted['attempt'], accepted['probe_id'])
        raise
    if context is not None:
        _consume_child_metadata(result.stderr, observation, context, result.returncode)
    return json.loads(result.stdout)


def read_map_origins(host, port, user, password, *, container_name=None, observation=None):
    actions = {'request': 'getmaplist'}
    if container_name is not None:
        return _request_container_engine(container_name, port, user, password, actions,
                                         **({'observation': observation} if observation is not None else {}))
    return _request_engine(host, port, user, password, actions)


def change_map(host, port, user, password, map_name, *, container_name=None, observation=None):
    if not map_name or not all(char.isalnum() or char in '_-' for char in map_name):
        raise ValueError('Unsafe NS2 map name')
    actions = {'command': '1', 'rcon': f'sv_changemap {map_name}'}
    if container_name is not None:
        return _request_container_engine(container_name, port, user, password, actions,
                                         **({'observation': observation} if observation is not None else {}))
    return _request_engine(host, port, user, password, actions)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host'); parser.add_argument('port',type=int)
    parser.add_argument('user'); parser.add_argument('password')
    parser.add_argument('map_name'); parser.add_argument('item_id')
    args=parser.parse_args()
    assert_map_origin(read_map_origins(args.host,args.port,args.user,args.password),args.map_name,args.item_id)
    print('Engine confirmed selected NS2 map belongs to its Workshop item')


if __name__=='__main__':
    main()
