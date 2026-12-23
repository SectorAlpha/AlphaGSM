"""CLI entry for the trusted outer QA supervisor, plus report-only unsupported lanes."""
import argparse
import json
import os
from pathlib import Path
import sys
import uuid

from .events import Reporter
from .manifest import load_manifest
from .providers.windows_sandbox import configuration, detect_support, launch, cleanup_profile
from .runs import Registry
from . import supervisor


def _default_state():
    return str(Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'alphagsm/qa')


def dispatch(arguments):
    commands = {'capabilities', 'preflight', 'run', 'list', 'report', 'cleanup', 'reap', 'wsb', 'windows-capabilities', 'windows-launch', 'windows-cleanup', 'availability', '_watch'}
    if not arguments or arguments[0] not in commands:
        return None
    parser = argparse.ArgumentParser(prog='alphagsm qa')
    parser.add_argument('command', choices=sorted(commands))
    parser.add_argument('value', nargs='?')
    parser.add_argument('parent', nargs='?', type=int)
    parser.add_argument('--state', default=_default_state())
    parser.add_argument('--ready-fd', type=int)
    parser.add_argument('--vm-pool')
    parser.add_argument('--vm-base-image')
    parser.add_argument('--vm-base-sha256')
    parser.add_argument('--observer')
    parser.add_argument('--observer-sha256')
    parser.add_argument('--artifact')
    parser.add_argument('--artifact-sha256')
    parser.add_argument('--publisher-thumbprint')
    parser.add_argument('--input')
    parser.add_argument('--memory', type=int, default=4096)
    parser.add_argument('--network', action='store_true')
    args = parser.parse_args(arguments)
    if args.command == 'capabilities':
        print(json.dumps({'schemaVersion': 1, 'providers': ['container', 'libvirt', 'multipass', 'windows-sandbox'], 'liveAcceptance': {'container': 'github', 'libvirt': 'dedicated-runner-required', 'multipass': 'unavailable', 'windows-sandbox': 'unavailable'}}))
        return 0
    reporter = Reporter(sys.stdout, 'qa-preflight')
    if args.command == 'availability':
        for provider, reason in [('libvirt', 'dedicated-trusted-runner-unconfigured'), ('multipass', 'dedicated-trusted-runner-unconfigured'),
                                 ('windows-sandbox', 'native-windows-sandbox-runner-unconfigured')]:
            reporter.emit('preflight', provider=provider, decision='unsupported', reason=reason)
        return 0
    if args.command == 'windows-capabilities':
        result = detect_support()
        print(json.dumps(result))
        return 0 if result['status'] == 'available' else 1
    try:
        if args.command == 'windows-cleanup':
            cleanup_profile(args.value)
            reporter.emit('cleanup', status='completed', reason='native-profile-artifacts-only')
            return 0
        if args.command == 'windows-launch':
            result = launch(args.input or '', args.artifact, args.artifact_sha256, args.publisher_thumbprint, args.memory, args.network)
            reporter.emit('run.started', status=result['status'], resource=result['profileId'],
                          reason='native-client-started-acceptance-unverified', controls=result['controls'])
            return 0
        if args.command == 'wsb':
            print(configuration(args.input or '', args.memory, args.network))
            return 0
        if args.command in {'preflight', 'run'}:
            manifest = load_manifest(args.value)
            reporter = Reporter(sys.stdout, manifest['runId'], manifest['limits']['logBytes'])
            vm_config = {'poolId': args.vm_pool, 'baseImage': args.vm_base_image, 'baseSha256': args.vm_base_sha256}
            if args.command == 'preflight':
                if manifest['provider'] not in {'container', 'libvirt'}:
                    supervisor.preflight(manifest, reporter)
                    return 1
                # A distinct immutable run ID allows a later real run of this same profile.
                manifest = dict(manifest, runId='qa-preflight-' + uuid.uuid4().hex)
                reporter = Reporter(sys.stdout, manifest['runId'], manifest['limits']['logBytes'])
                supervisor.run(manifest, Registry(args.state), reporter, execute_candidate=False,
                               observer=args.observer, observer_sha256=args.observer_sha256, vm_config=vm_config)
                return 0
            registry = Registry(args.state)
            report_path = registry.directory / (manifest['runId'] + '.jsonl')
            fd = os.open(report_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as output:
                reporter = Reporter(output, manifest['runId'], manifest['limits']['logBytes'])
                try:
                    supervisor.run(manifest, registry, reporter, observer=args.observer, observer_sha256=args.observer_sha256, vm_config=vm_config)
                except Exception:
                    reporter.emit('run.finished', status='failed', reason='required-boundary-or-scenario-failed')
                    raise
            return 0
        registry = Registry(args.state)
        if args.command == '_watch':
            supervisor.watch(registry, args.value, args.parent, ready_fd=args.ready_fd)
        elif args.command == 'report':
            registry.get(args.value)
            fd = os.open(registry.directory / (args.value + '.jsonl'), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'r', encoding='utf-8') as source:
                sys.stdout.write(source.read(268435456))
        elif args.command == 'list':
            # Immutable IDs stay private; public output uses aliases and deadlines only.
            print(json.dumps([{key: row[key] for key in ('runId', 'provider', 'status', 'expiresAt')}
                              for row in registry.records()]))
        elif args.command == 'cleanup':
            supervisor.cleanup(registry, args.value)
        elif args.command == 'reap':
            for record in registry.iter_expired():
                supervisor.cleanup(registry, record['runId'])
        return 0
    except Exception:
        # Fixed text: provider exceptions may contain host paths, environment or credentials.
        Reporter(sys.stdout, 'qa-preflight').emit('run.finished', status='failed', reason='required-boundary-or-scenario-failed')
        return 1
