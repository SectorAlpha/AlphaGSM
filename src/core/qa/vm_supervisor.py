"""Trusted outer VM orchestration; functional candidate code stays inside the guest."""
import hashlib
from pathlib import Path
import uuid
import time

from .events import require_controls
from .providers.libvirt import LibvirtProvider, GUEST_PATHS


def cleanup_record(record, directory):
    state = record.get('providerState')
    if state is None:
        return
    if state['domainUUID'] != record['providerId'] or state['ownershipToken'] != record['ownershipToken']:
        raise ValueError('vm-ownership-denied')
    LibvirtProvider({'poolId': state['poolId']}).destroy(state)
    private = Path(directory) / record['runId']
    if private.exists():
        if private.is_symlink():
            raise ValueError('vm-private-files-cleanup-denied')
        allowed = {'root-volume.xml', 'seed-volume.xml', 'user-data', 'meta-data', 'seed.iso', 'domain.xml'}
        files = list(private.iterdir())
        if any(path.name not in allowed or path.is_dir() for path in files):
            raise ValueError('vm-private-files-cleanup-denied')
        for path in files:
            path.unlink()
        private.rmdir()


def run_vm(manifest, registry, reporter, config, execute_candidate=True):
    from . import supervisor
    run_id = manifest['runId']
    record = registry.reserve(run_id, 'libvirt', manifest['limits']['leaseSeconds'])
    watcher = None
    provider = None
    state = None
    requested = {name: {'status': 'requested', 'requested': manifest['limits'][field]}
                 for name, field in [('cpu', 'cpu'), ('memory', 'memoryMiB'), ('disk', 'diskMiB'), ('lease', 'leaseSeconds')]}
    reporter.emit('preflight', provider='libvirt', decision='requested', controls=requested)
    try:
        provider = LibvirtProvider(config)
        provider.deadline = time.monotonic() + max(0, record['expiresAt'] - time.time())
        provider.preflight(manifest)
        if provider.deadline <= time.monotonic():
            raise ValueError('vm-lease-expired')
        domain_id = str(uuid.uuid4())
        registry.attach(run_id, domain_id)
        state = provider.plan(manifest, run_id, record['ownershipToken'], domain_id)
        registry.set_provider_state(run_id, state)
        watcher = supervisor._start_watcher(registry, run_id)
        directory = registry.directory / run_id
        provider.create(manifest, state, directory, lambda value: registry.set_provider_state(run_id, value))
        controls = provider.observe(manifest, state, lease_enforced=True)
        reporter.emit('isolation.check', provider='libvirt', controls=controls)
        require_controls(set(manifest['mandatory']) | {'cpu', 'memory', 'disk', 'lease', 'mounts', 'network'}, controls)
        if not execute_candidate:
            reporter.emit('run.finished', status='completed', reason='observed-vm-preflight-only')
            return
        settings = manifest['vm']
        if manifest['game'] != 'minecraft.vanilla' or settings.get('acceptEula') is not True:
            raise ValueError('explicit-minecraft-profile-required')
        provider.wait_agent(state)
        # Only trusted base-image commands run before candidate transfer.
        provider.guest_exec(state, '/usr/bin/cloud-init', ['status', '--wait'], timeout=180)
        for role, key in [('core', 'coreArtifact'), ('minecraft', 'minecraftArtifact')]:
            artifact = settings[key]
            provider.transfer(state, role, artifact['path'], artifact['sha256'])
        script = Path(__file__).parent / 'guest/minecraft_scenario.py.txt'
        provider.transfer(state, 'scenario', script, hashlib.sha256(script.read_bytes()).hexdigest())
        options = [str(settings['javaMajor']), str(manifest['limits']['logBytes']),
                   str(settings.get('readyTimeoutSeconds', 180)), str(settings.get('installTimeoutSeconds', 900)),
                   str(manifest['limits']['memoryMiB'])]
        provider.guest_exec(state, '/usr/bin/python3', [GUEST_PATHS['scenario'], *options],
                            timeout=settings.get('installTimeoutSeconds', 900) + settings.get('readyTimeoutSeconds', 180) + 180)
        events = provider.report(state, manifest['limits']['logBytes'])
        if not events or events[-1] != {'step': 'shutdown', 'status': 'completed'} or any(event['status'] != 'completed' for event in events):
            raise ValueError('minecraft-scenario-failed')
        for event in events:
            reporter.emit('access.check', resource='qa-minecraft', operation=event['step'], decision='allowed', reason='guest-scenario-completed')
        reporter.emit('run.finished', status='completed', reason='minecraft-guest-lifecycle')
    finally:
        supervisor.cleanup(registry, run_id)
        reporter.emit('cleanup', status='completed', reason='owned-domain-uuid-and-volume-keys')
        if watcher:
            watcher.wait(timeout=5)
