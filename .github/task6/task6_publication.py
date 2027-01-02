"""Bounded publication inventory only; no game/project imports or semantic claims."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


FIXED = ('source-proof.json', 'invocation.json', 'prestart.json',
         'pytest-phases.json', 'outcome.json')
MAX_VALIDATED = 192
MAX_FILES = 197
MAX_FILE_BYTES = 65536
MAX_MANIFEST_BYTES = 65536
OUTCOMES = ('success', 'failure', 'skipped', 'cancelled')


def _reject():
    raise ValueError('publication_unavailable')


def _canonical(value):
    try:
        data = json.dumps(value, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=True, allow_nan=False).encode('ascii')
    except (TypeError, ValueError, OverflowError):
        _reject()
    if len(data) > MAX_MANIFEST_BYTES:
        _reject()
    return data


def _root(value):
    path = Path(value).absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        _reject()
    if not stat.S_ISDIR(path.lstat().st_mode):
        _reject()
    return path


def _relative(name):
    if not isinstance(name, str):
        _reject()
    if name in FIXED:
        return name
    prefix = 'validated/'
    if not name.startswith(prefix):
        _reject()
    basename = name[len(prefix):]
    if (len(basename) > 160 or not re.fullmatch(r'[A-Za-z0-9_.-]+\.jsonl', basename)
            or basename in ('.', '..') or '/' in basename or '\\' in basename):
        _reject()
    return name


def _hash(path):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_FILE_BYTES:
        _reject()
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, 'rb') as source:
        opened = os.fstat(source.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > MAX_FILE_BYTES
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            _reject()
        data = source.read(MAX_FILE_BYTES + 1)
        after = os.fstat(source.fileno())
    if (len(data) > MAX_FILE_BYTES or len(data) != opened.st_size
            or (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        _reject()
    return hashlib.sha256(data).hexdigest()


def _validated(root):
    directory = root / 'validated'
    try:
        mode = directory.lstat().st_mode
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(mode):
        _reject()
    result = []
    for path in directory.iterdir():
        if len(result) >= MAX_VALIDATED:
            _reject()
        name = _relative('validated/' + path.name)
        if not stat.S_ISREG(path.lstat().st_mode):
            _reject()
        result.append(name)
    return result


def _check_manifest(manifest):
    if (not isinstance(manifest, dict)
            or set(manifest) != {'schema_version', 'mode', 'helper_outcome', 'files'}
            or type(manifest['schema_version']) is not int or manifest['schema_version'] != 1
            or manifest['mode'] not in ('proof', 'execute')
            or manifest['helper_outcome'] not in OUTCOMES
            or not isinstance(manifest['files'], list)
            or len(manifest['files']) > MAX_FILES):
        _reject()
    _canonical(manifest)
    names = []
    for row in manifest['files']:
        if (not isinstance(row, dict) or set(row) != {'path', 'sha256'}
                or not isinstance(row['sha256'], str)
                or not re.fullmatch('[a-f0-9]{64}', row['sha256'])):
            _reject()
        names.append(_relative(row['path']))
    if names != sorted(names) or len(set(names)) != len(names):
        _reject()
    validated = sum(name.startswith('validated/') for name in names)
    if validated > MAX_VALIDATED:
        _reject()
    if manifest['mode'] == 'proof' and any(name != FIXED[0] for name in names):
        _reject()
    if manifest['helper_outcome'] == 'success':
        if manifest['mode'] == 'proof':
            if names != [FIXED[0]]:
                _reject()
        elif not set(FIXED) <= set(names) or validated == 0:
            _reject()
    return names


def build_manifest(root, *, mode, helper_outcome):
    """Hash only fixed files and already source-selected validated JSONL files."""
    if mode not in ('proof', 'execute') or helper_outcome not in OUTCOMES:
        _reject()
    root = _root(root)
    if mode == 'proof' and (any(os.path.lexists(root / name) for name in FIXED[1:])
                            or next(root.glob('validated/*.jsonl'), None) is not None):
        _reject()
    names = []
    for name in (FIXED if mode == 'execute' else FIXED[:1]):
        try:
            (root / name).lstat()
        except FileNotFoundError:
            continue
        names.append(name)
    if mode == 'execute':
        names.extend(_validated(root))
    if len(names) > MAX_FILES:
        _reject()
    manifest = {'schema_version': 1, 'mode': mode, 'helper_outcome': helper_outcome,
                'files': [{'path': name, 'sha256': _hash(root / name)} for name in sorted(names)]}
    _check_manifest(manifest)
    return manifest


def verify_publication(root, manifest):
    """Verify an independently downloaded exact inventory, never game semantics."""
    expected = _check_manifest(manifest)
    if manifest['helper_outcome'] != 'success':
        _reject()
    root = _root(root)
    names = []
    seen = 0
    for path in root.iterdir():
        seen += 1
        if seen > len(FIXED) + 1:
            _reject()
        if path.name == 'validated':
            names.extend(_validated(root))
        elif path.name in FIXED:
            if not stat.S_ISREG(path.lstat().st_mode):
                _reject()
            names.append(path.name)
        else:
            _reject()
    if sorted(names) != expected:
        _reject()
    actual = [{'path': name, 'sha256': _hash(root / name)} for name in sorted(names)]
    if actual != manifest['files']:
        _reject()
    return True


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            _reject()
        value[key] = item
    return value


def _read_manifest(value):
    if not isinstance(value, str) or len(value.encode('utf-8')) > MAX_MANIFEST_BYTES:
        _reject()
    return json.loads(value, object_pairs_hook=_pairs,
                      parse_constant=lambda _value: _reject())


def main(argv=None):
    parser = argparse.ArgumentParser(description='Verify bounded metadata publication only')
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build')
    build.add_argument('root')
    build.add_argument('--mode', choices=('proof', 'execute'), required=True)
    build.add_argument('--helper-outcome', choices=OUTCOMES, required=True)
    build.add_argument('--github-output', required=True)
    verify = commands.add_parser('verify')
    verify.add_argument('root')
    verify.add_argument('--manifest-env', required=True)
    options = parser.parse_args(argv)
    if options.command == 'build':
        manifest = build_manifest(options.root, mode=options.mode,
                                  helper_outcome=options.helper_outcome)
        with open(options.github_output, 'a', encoding='ascii') as output:
            output.write('manifest=' + _canonical(manifest).decode('ascii') + '\n')
    else:
        manifest = _read_manifest(os.environ[options.manifest_env])
        verify_publication(options.root, manifest)
        print('Task6 publication inventory verified')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print('Task6 publication verification stopped', file=sys.stderr)
        sys.exit(2)
