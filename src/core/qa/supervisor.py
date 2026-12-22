"""Outer container observer and owned cleanup; no experimental broker authority leaks."""
import json
import os
from pathlib import Path
import subprocess
import select
import sys
import time

from .events import require_controls
from .providers import container
from .providers.observer import prepare_observer
from .trust import verify_image


def cleanup(registry, run_id):
    record = registry.get(run_id)
    if record['status'] == 'cleaned':
        return
    if record['provider'] == 'libvirt':
        from .vm_supervisor import cleanup_record
        cleanup_record(record, registry.directory)
        registry.finish(run_id)
        return
    if record['provider'] != 'container':
        if record['providerId'] is not None:
            raise ValueError('unsupported-provider-cleanup')
        registry.finish(run_id)
        return
    if record['providerId'] is None:
        # Recover a crash after Engine create but before attaching its returned ID.
        ids = container.command('ps', '-aq', '--no-trunc',
                                '--filter', 'label=net.sector-alpha.qa=' + record['runId'],
                                '--filter', 'label=net.sector-alpha.qa-owner=' + record['ownershipToken']).splitlines()
        if len(ids) > 1:
            raise ValueError('ambiguous-owned-creation')
        if ids:
            record = registry.attach(run_id, ids[0])
    if record['providerId']:
        container.cleanup(record)
    registry.finish(run_id)


def watch(registry, run_id, parent_pid, ready_fd=None):
    """Independent lease helper also notices parent termination; reaper covers helper/host loss."""
    initial = registry.get(run_id)
    if initial['status'] != 'active' or not initial['providerId']:
        raise ValueError('lease-helper-unavailable')
    deadline = time.monotonic() + max(0, initial['expiresAt'] - time.time())
    if ready_fd is not None:
        os.write(ready_fd, b'1')
        os.close(ready_fd)
    while True:
        record = registry.get(run_id)
        if record['status'] == 'cleaned':
            return
        alive = True
        try:
            os.kill(parent_pid, 0)
        except ProcessLookupError:
            alive = False
        if not alive or time.monotonic() >= deadline or time.time() >= record['expiresAt']:
            cleanup(registry, run_id)
            return
        time.sleep(1)


def _start_watcher(registry, run_id):
    prefix = [sys.executable] if getattr(sys, 'frozen', False) else [sys.executable, str(Path(__file__).resolve().parents[3] / 'alphagsm')]
    read_fd, write_fd = os.pipe()
    child = None
    try:
        child = subprocess.Popen([*prefix, 'qa', '_watch', run_id, str(os.getpid()),
                                  '--state', str(registry.directory), '--ready-fd', str(write_fd)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, pass_fds=(write_fd,))
        os.close(write_fd)
        write_fd = None
        readable, _, _ = select.select([read_fd], [], [], 5)
        if not readable or os.read(read_fd, 1) != b'1' or child.poll() is not None:
            raise ValueError('lease-helper-unavailable')
        return child
    except Exception:
        if child and child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        raise
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)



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
