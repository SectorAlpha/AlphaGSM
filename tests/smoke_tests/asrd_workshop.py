"""Reactive Drop native engine map ownership evidence over authenticated RCON."""

import json
from pathlib import Path
import re
import subprocess
import sys

from utils.query import _source_rcon_command_once


def native_map_owners(text):
    """Read actual engine Workshop mappings; never infer ownership from filenames."""
    return dict(re.findall(
        r'^\s*maps/([A-Za-z0-9_-]+)\.bsp\s+->\s+([1-9][0-9]*)\s*$', text, re.MULTILINE))


def query_native_maps(host, port, password):
    return native_map_owners(_source_rcon_command_once(
        host, port, password, 10, 'rd_dump_workshop_mapping_server maps/'))


def change_map(host, port, password, map_name):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', map_name):
        raise ValueError('Unsafe Reactive Drop map name')
    return _source_rcon_command_once(host, port, password, 10, f'changelevel {map_name}')


def report_native_workshop_failure(script, server, host, port, password, *, item,
                                  selected_map, owners, install_dir):
    """Capture bounded read-only engine evidence before the smoke's cleanup."""
    limit = 16 * 1024

    def emit(label, value):
        text = str(value)
        if password:
            text = text.replace(password, '[redacted]')
        text = re.sub(r'(?im)^.*\b[\w-]*(?:password|passwd|authorization|secret|token|credential|setsteamaccount)[\w-]*\b.*$',
                      '[redacted sensitive line]', text)
        print(f'[diagnostic] {label}:\n{text[-limit:]}', flush=True)

    emit('Reactive Drop Workshop target', f'item={item} selected_map={selected_map!r}')
    emit('Parsed Workshop ownership', json.dumps(owners, sort_keys=True))
    try:
        mapping = _source_rcon_command_once(
            host, port, password, 5, 'rd_dump_workshop_mapping_server maps/')
        emit('Native Workshop mapping', mapping)
    except (OSError, RuntimeError, ValueError) as exc:
        emit('Native Workshop mapping unavailable', exc)
    try:
        result = subprocess.run([sys.executable, script, server, 'info', '--json'],
                                capture_output=True, text=True, timeout=10, check=False)
        emit(f'Native server info (exit {result.returncode})', result.stdout or result.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        emit('Native server info unavailable', exc)
    try:
        root = Path(install_dir).resolve()
        console = root / 'reactivedrop/console.log'
        if console.is_symlink() or not console.resolve().is_relative_to(root):
            raise OSError('Refusing native console path outside the owned game directory')
        if not console.is_file():
            raise OSError('Native console log is not a regular file')
        with console.open('rb') as handle:
            size = handle.seek(0, 2)
            start = max(0, size - limit)
            handle.seek(start)
            tail = handle.read(limit)
        if start:
            tail = tail.partition(b'\n')[2]
        emit('Native console tail', tail.decode('utf-8', errors='replace'))
    except OSError as exc:
        emit('Native console tail unavailable', exc)
