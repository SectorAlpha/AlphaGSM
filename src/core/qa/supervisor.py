"""Outer container observer and owned cleanup; no experimental broker authority leaks."""
import json
import os
from pathlib import Path

from .events import require_controls
from .lifecycle import cleanup, watch, start_watcher as _start_watcher
from .providers import container
from .providers.observer import prepare_observer
from .trust import verify_image


def preflight(manifest, reporter):
    limits = manifest['limits']
    requested = {name: {'requested': limits[field], 'status': 'requested'}
                 for name, field in [('cpu', 'cpu'), ('memory', 'memoryMiB'), ('disk', 'diskMiB'),
                                     ('processes', 'processes'), ('lease', 'leaseSeconds')]}
    for name, value in [('mounts', 'none'), ('network', manifest['network']), ('brokerGrants', 'none')]:
        requested[name] = {'requested': value, 'status': 'requested'}
    reporter.emit('preflight', controls=requested, provider=manifest['provider'], decision='requested')
    if manifest['provider'] != 'container':
        reason = ('immutable-instance-observer-unavailable' if manifest['provider'] == 'multipass'
                  else 'native-sandbox-acceptance-unavailable')
        reporter.emit('preflight', decision='unsupported', provider=manifest['provider'], reason=reason)
        raise ValueError(reason)
    if manifest['network'] != 'none' or manifest['game'] != 'cli-smoke':
        raise ValueError('offline-cli-only-use-vm-for-game-install')
    proof = verify_image(manifest['image'])
    reporter.emit('image.proof', status=proof['status'])
    info = json.loads(container.command('info', '--format', '{{json .}}'))
    rootless = any('rootless' in item for item in info.get('SecurityOptions', []))
    if manifest.get('requireRootless', True) and not rootless:
        raise ValueError('rootless-required')
    if not rootless and not (os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'):
        raise ValueError('rootful-requires-disposable-github-runner')
    if info.get('CgroupVersion') != '2':
        raise ValueError('cgroup-v2-required')
    # Maintain a reserve; do not allocate all available host memory or processors.
    limits = manifest['limits']
    if info.get('MemTotal', 0) < (limits['memoryMiB'] + 1024) * 1048576 or info.get('NCPU', 0) < limits['cpu'] + 1:
        raise ValueError('host-reserve-unavailable')
    image = json.loads(container.command('image', 'inspect', manifest['image']['reference']))[0]
    image_id = image['Id']
    if manifest['image']['proof'] == 'local-build' and image_id != manifest['image']['reference']:
        raise ValueError('image-identity-drift')
    reporter.emit('preflight', decision='allowed', provider='container', reason='outer-provider-available',
                  providerVersion=info.get('ServerVersion', 'unknown'))
    return image_id, rootless


def run(manifest, registry, reporter, execute_candidate=True, observer=None, observer_sha256=None, vm_config=None):
    if manifest['provider'] == 'libvirt':
        from .vm_supervisor import run_vm
        return run_vm(manifest, registry, reporter, vm_config or {}, execute_candidate=execute_candidate)
    run_id = manifest['runId']
    record = registry.reserve(run_id, manifest['provider'], manifest['limits']['leaseSeconds'])
    watcher = None
    attempted_create = False
    try:
        image_id, rootless = preflight(manifest, reporter)
        observer = prepare_observer(observer or os.environ.get('ALPHAGSM_QA_OBSERVER', ''),
                                    observer_sha256 or os.environ.get('ALPHAGSM_QA_OBSERVER_SHA256', ''),
                                    registry.directory)
        arguments = container.create_arguments(manifest, image_id, record['ownershipToken'], observer=observer)
        attempted_create = True
        container_id = container.command(*arguments[1:])
        registry.attach(run_id, container_id)
        watcher = _start_watcher(registry, run_id)
        container.command('start', container_id)
        controls = container.observe(manifest, container_id, observer=observer)
        controls['lease'] = {'requested': manifest['limits']['leaseSeconds'], 'status': 'enforced', 'observed': manifest['limits']['leaseSeconds']}
        controls['rootless'] = {'requested': 'rootless', 'observed': 'rootless' if rootless else 'disposable-github', 'status': 'enforced' if rootless else 'unsupported'}
        reporter.emit('isolation.check', controls=controls)
        require_controls(set(manifest['mandatory']) | {'cpu', 'memory', 'disk', 'processes', 'mounts', 'network', 'lease'}, controls)
        reporter.emit('run.started', resource='candidate', reason='limits-observed')
        if execute_candidate:
            # Fixed offline CLI scenario; caller-supplied shell/argv never runs on the host.
            container.command('exec', container_id, 'python', '/opt/alphagsm/alphagsm', 'qa', 'capabilities', discard_output=True)
            reporter.emit('access.check', operation='cli.capabilities', decision='allowed', reason='offline-cli-completed')
            reporter.emit('access.check', operation='engine.socket', decision='denied', reason='no-engine-mount')
            reporter.emit('access.check', operation='broker.owner', decision='denied', reason='no-broker-mount')
        reporter.emit('run.finished', status='completed',
                      reason='offline-cli-smoke' if execute_candidate else 'observed-preflight-only')
    finally:
        if attempted_create:
            cleanup(registry, run_id)
        else:
            registry.finish(run_id)
        reporter.emit('cleanup', status='completed', reason='owned-full-id')
        if watcher:
            watcher.wait(timeout=5)
    return None
