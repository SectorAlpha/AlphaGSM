"""UUID-backed libvirt/KVM adapter with thick block disks and a no-NIC first profile.

The trusted outer configuration selects the base image and pool. Candidate data
never chooses a hypervisor URI, XML fragment, emulator, host mount or provider argv.
"""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET

from core.control.errors import ControlError
from core.control.runtime import _bounded_run
from ..events import require_controls

NAMESPACE = 'urn:alphagsm:qa:1'
MIB = 1048576
SEED_BYTES = 4 * MIB
GUEST_PATHS = {'core': '/opt/alphagsm-qa/alphagsm',
               'minecraft': '/opt/alphagsm-qa/minecraft_server.jar',
               'scenario': '/opt/alphagsm-qa/scenario.py'}


def _uuid(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError('immutable-vm-uuid-required')
    return value


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r'qa-[a-z0-9-]{1,120}', value):
        raise ValueError('invalid-owned-provider-name')
    return value


def _text(root, name, value, **attributes):
    element = ET.SubElement(root, name, attributes)
    element.text = str(value)
    return element


def volume_xml(name, capacity):
    _name(name)
    if not isinstance(capacity, int) or isinstance(capacity, bool) or not MIB <= capacity <= 512 * 1024**3:
        raise ValueError('invalid-volume-capacity')
    root = ET.Element('volume')
    _text(root, 'name', name)
    _text(root, 'capacity', capacity, unit='bytes')
    _text(root, 'allocation', capacity, unit='bytes')
    ET.SubElement(ET.SubElement(root, 'target'), 'format', {'type': 'raw'})
    return ET.tostring(root, encoding='unicode')


def domain_xml(domain_id, run_id, nonce, pool_name, root_volume, seed_volume, limits,
               emulator='/usr/bin/qemu-system-x86_64'):
    _uuid(domain_id)
    _name(run_id)
    _name(root_volume)
    _name(seed_volume)
    if not re.fullmatch(r'[0-9a-f]{64}', nonce) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', pool_name):
        raise ValueError('invalid-vm-ownership')
    if limits['memoryMiB'] < 2048:
        raise ValueError('vm-memory-budget-too-small')
    root = ET.Element('domain', {'type': 'kvm'})
    _text(root, 'name', 'qa-' + uuid.UUID(domain_id).hex)
    _text(root, 'uuid', domain_id)
    ET.SubElement(ET.SubElement(root, 'metadata'), '{' + NAMESPACE + '}run', {'id': run_id, 'nonce': nonce})
    # The caller's host RAM budget includes 512 MiB reserved for the VMM.
    for field in ('memory', 'currentMemory'):
        _text(root, field, limits['memoryMiB'] - 512, unit='MiB')
    _text(root, 'vcpu', limits['cpu'], placement='static')
    tune = ET.SubElement(root, 'cputune')
    _text(tune, 'global_period', 100000)
    _text(tune, 'global_quota', limits['cpu'] * 100000)
    memory = ET.SubElement(root, 'memtune')
    _text(memory, 'hard_limit', limits['memoryMiB'], unit='MiB')
    _text(memory, 'swap_hard_limit', limits['memoryMiB'], unit='MiB')
    operating_system = ET.SubElement(root, 'os')
    _text(operating_system, 'type', 'hvm', arch='x86_64', machine='q35')
    ET.SubElement(operating_system, 'boot', {'dev': 'hd'})
    features = ET.SubElement(root, 'features')
    ET.SubElement(features, 'acpi')
    ET.SubElement(features, 'apic')
    ET.SubElement(root, 'cpu', {'mode': 'host-passthrough', 'check': 'none'})
    for event in ('on_poweroff', 'on_crash'):
        _text(root, event, 'destroy')
    _text(root, 'on_reboot', 'restart')
    devices = ET.SubElement(root, 'devices')
    _text(devices, 'emulator', emulator)
    for role, target, bus, device in [(root_volume, 'vda', 'virtio', 'disk'), (seed_volume, 'sda', 'sata', 'cdrom')]:
        disk = ET.SubElement(devices, 'disk', {'type': 'volume', 'device': device})
        ET.SubElement(disk, 'driver', {'name': 'qemu', 'type': 'raw', 'cache': 'none'})
        ET.SubElement(disk, 'source', {'pool': pool_name, 'volume': role})
        ET.SubElement(disk, 'target', {'dev': target, 'bus': bus})
        if device == 'cdrom':
            ET.SubElement(disk, 'readonly')
    ET.SubElement(devices, 'controller', {'type': 'sata', 'index': '0'})
    channel = ET.SubElement(devices, 'channel', {'type': 'unix'})
    ET.SubElement(channel, 'target', {'type': 'virtio', 'name': 'org.qemu.guest_agent.0'})
    ET.SubElement(devices, 'memballoon', {'model': 'none'})
    return ET.tostring(root, encoding='unicode')


def host_facts():
    missing = [name for name in ('virsh', 'cloud-localds', 'lvs') if shutil.which(name) is None]
    memory = 0
    if platform.system() == 'Linux':
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                memory = int(line.split()[1]) // 1024
    return {'kvm': platform.system() == 'Linux' and os.access('/dev/kvm', os.R_OK | os.W_OK),
            'architecture': platform.machine(), 'tools': missing, 'cpu': os.cpu_count() or 0, 'memoryMiB': memory}


@contextmanager
def approved_file(path, expected, maximum):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink() or not re.fullmatch(r'[0-9a-f]{64}', expected or ''):
        raise ValueError('approved-artifact-required')
    digest, total = hashlib.sha256(), 0
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(descriptor, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError('approved-artifact-required')
        while True:
            chunk = source.read(MIB)
            if not chunk:
                break
            total += len(chunk)
            if total > maximum:
                raise ValueError('artifact-too-large')
            digest.update(chunk)
        if not total or digest.hexdigest() != expected:
            raise ValueError('artifact-identity-mismatch')
        source.seek(0)
        yield source, total


def hash_file(path, expected, maximum):
    with approved_file(path, expected, maximum) as (_source, total):
        return total


def read_cgroup(thread_ids):
    """Observe host kernel controls using provider-reported QEMU threads, never guest output."""
    processes = set()
    for thread_id in thread_ids:
        if not isinstance(thread_id, int) or thread_id < 1:
            raise ValueError('vm-cgroup-evidence-unavailable')
        status = (Path('/proc') / str(thread_id) / 'status').read_text()
        processes.update(int(line.split()[1]) for line in status.splitlines() if line.startswith('Tgid:'))
    if len(processes) != 1:
        raise ValueError('vm-cgroup-evidence-unavailable')
    rows = (Path('/proc') / str(processes.pop()) / 'cgroup').read_text().splitlines()
    unified = [line[3:] for line in rows if line.startswith('0::/')]
    if len(unified) != 1 or '..' in Path(unified[0]).parts:
        raise ValueError('vm-cgroup-evidence-unavailable')
    boundary = Path('/sys/fs/cgroup')
    current = boundary / unified[0].lstrip('/')
    cpu, memory = [], []
    while current != boundary and boundary in current.parents:
        if (current / 'cpu.max').exists():
            quota, period = (current / 'cpu.max').read_text().split()
            if quota != 'max':
                cpu.append(int(quota) / int(period))
        if (current / 'memory.max').exists():
            value = (current / 'memory.max').read_text().strip()
            if value != 'max':
                memory.append(int(value))
        current = current.parent
    return {'cpu': min(cpu) if cpu else None, 'memoryBytes': min(memory) if memory else None}


class LibvirtProvider:
    def __init__(self, config, runner=None, host_facts=None, cgroup_reader=None):
        self.config = config
        _uuid(config['poolId'])
        self.runner = runner
        self.host_facts = host_facts or globals()['host_facts']
        self.cgroup_reader = cgroup_reader or read_cgroup
        self.pool_name, self.emulator = None, None
        self.execution = {'deadline': None, 'cleaning': False, 'authorizedDomain': None}

    def tool(self, argv, timeout=120):
        if not self.execution['cleaning'] and self.execution['deadline'] is not None:
            remaining = self.execution['deadline'] - time.monotonic()
            if remaining <= 0:
                raise ValueError('vm-lease-expired')
            timeout = min(timeout, max(.1, remaining))
        try:
            if self.runner:
                return self.runner(argv, timeout=timeout)
            result = _bounded_run(argv, timeout=timeout)
            if result.returncode:
                raise ValueError('libvirt-operation-unavailable')
            return result.stdout.strip()
        except (OSError, ControlError, subprocess.SubprocessError) as error:
            raise ValueError('libvirt-operation-unavailable') from error

    def call(self, operation, *arguments, timeout=120):
        return self.tool(['virsh', '--connect', 'qemu:///system', operation, *map(str, arguments)], timeout=timeout)

    def preflight(self, manifest):
        facts, limits = self.host_facts(), manifest['limits']
        if not facts.get('kvm') or facts.get('architecture', 'x86_64') not in {'x86_64', 'AMD64'}:
            raise ValueError('virtualization-unavailable')
        if facts.get('tools'):
            raise ValueError('vm-provider-prerequisites-unavailable')
        if set(manifest.get('mandatory', [])) & {'processes', 'rootless'}:
            raise ValueError('vm-required-control-unavailable')
        if manifest['network'] != 'none':
            raise ValueError('vm-network-enforcement-unavailable')
        if limits['diskMiB'] % 4:
            raise ValueError('vm-disk-alignment-unavailable')
        if limits['memoryMiB'] < 2048 or facts['memoryMiB'] < limits['memoryMiB'] + 1024 or facts['cpu'] < limits['cpu'] + 1:
            raise ValueError('vm-host-reserve-unavailable')
        self.call('pool-refresh', self.config['poolId'])
        pool = ET.fromstring(self.call('pool-dumpxml', self.config['poolId']))
        if pool.get('type') != 'logical' or pool.findtext('uuid') != self.config['poolId']:
            raise ValueError('disk-enforcement-unavailable')
        if int(pool.findtext('available', '0')) < limits['diskMiB'] * MIB + 1024 * MIB:
            raise ValueError('vm-disk-reserve-unavailable')
        group = pool.findtext('source/name')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', group or ''):
            raise ValueError('vm-pool-identity-unavailable')
        # Confirm permission to observe the backing LVM before allocating anything.
        self.tool(['lvs', '--reportformat', 'json', '-o', 'lv_uuid', '--select', 'vg_name=' + group])
        self.pool_name = pool.findtext('name')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', self.pool_name or ''):
            raise ValueError('vm-pool-identity-unavailable')
        capabilities = ET.fromstring(self.call('capabilities'))
        architecture = capabilities.find("guest/arch[@name='x86_64']")
        if architecture is None or architecture.find("domain[@type='kvm']") is None:
            raise ValueError('virtualization-unavailable')
        self.emulator = architecture.findtext('emulator') or architecture.findtext("domain[@type='kvm']/emulator")
        if not self.emulator or not Path(self.emulator).is_absolute():
            raise ValueError('vm-provider-prerequisites-unavailable')
        maximum = (limits['diskMiB'] - 516) * MIB
        if Path(self.config['baseImage']).stat().st_mode & 0o222:
            raise ValueError('trusted-base-image-must-be-readonly')
        hash_file(self.config['baseImage'], self.config['baseSha256'], maximum)
        return {'status': 'available', 'poolId': self.config['poolId']}

    def plan(self, manifest, run_id, nonce, domain_id):
        _uuid(domain_id)
        _name(run_id)
        if not re.fullmatch(r'[0-9a-f]{64}', nonce):
            raise ValueError('invalid-vm-ownership')
        stem = 'qa-' + uuid.UUID(domain_id).hex + '-' + nonce
        return {'domainUUID': domain_id, 'runId': run_id, 'ownershipToken': nonce, 'poolId': self.config['poolId'],
                'poolName': self.pool_name, 'rootVolumeName': stem + '-root', 'seedVolumeName': stem + '-seed',
                'rootVolumeKey': None, 'seedVolumeKey': None, 'rootVolumeUUID': None, 'seedVolumeUUID': None, 'domainDefined': False,
                'rootCapacity': manifest['limits']['diskMiB'] * MIB - SEED_BYTES, 'seedCapacity': SEED_BYTES}

    def _volume(self, state, role, enforce_limits=True):
        key, name = state.get(role + 'VolumeKey'), state[role + 'VolumeName']
        if not key or not key.startswith('/dev/') or '\n' in key:
            raise ValueError('vm-volume-identity-unavailable')
        if self.call('vol-pool', key, '--uuid').strip() != state['poolId']:
            raise ValueError('vm-volume-identity-unavailable')
        volume = ET.fromstring(self.call('vol-dumpxml', key, '--pool', state['poolId']))
        if (volume.get('type') != 'block' or volume.findtext('name') != name or volume.findtext('key') != key or
                volume.find('target/format') is None or volume.find('target/format').get('type') != 'raw'):
            raise ValueError('vm-volume-identity-unavailable')
        evidence = json.loads(self.tool(['lvs', '--reportformat', 'json', '--units', 'b', '--nosuffix',
                                         '-o', 'lv_uuid,segtype,lv_size,lv_name', '--', key]))['report'][0]['lv']
        if len(evidence) != 1 or evidence[0]['segtype'].strip() not in {'linear', 'striped'}:
            raise ValueError('disk-enforcement-unavailable')
        identity = evidence[0]['lv_uuid'].strip()
        if (not re.fullmatch(r'[A-Za-z0-9-]{16,128}', identity) or evidence[0]['lv_name'].strip() != name or
                state.get(role + 'VolumeUUID') not in (None, identity)):
            raise ValueError('vm-volume-identity-unavailable')
        state[role + 'VolumeUUID'] = identity
        if enforce_limits and (int(volume.findtext('capacity', '0')) != state[role + 'Capacity'] or
                               int(volume.findtext('allocation', '0')) < state[role + 'Capacity'] or
                               int(float(evidence[0]['lv_size'])) != state[role + 'Capacity']):
            raise ValueError('disk-enforcement-unavailable')
        return volume

    def _owned_domain(self, state):
        root = ET.fromstring(self.call('dumpxml', _uuid(state['domainUUID'])))
        marker = root.find('metadata/{' + NAMESPACE + '}run')
        if (root.findtext('uuid') != state['domainUUID'] or marker is None or
                marker.get('id') != state['runId'] or marker.get('nonce') != state['ownershipToken']):
            raise ValueError('vm-ownership-denied')
        return root

    def create(self, manifest, state, directory, persist):
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for role in ('root', 'seed'):
            path = directory / (role + '-volume.xml')
            path.write_text(volume_xml(state[role + 'VolumeName'], state[role + 'Capacity']))
            self.call('vol-create', '--pool', state['poolId'], str(path))
            state[role + 'VolumeKey'] = self.call('vol-key', state[role + 'VolumeName'], '--pool', state['poolId'])
            persist(state)
            self._volume(state, role)
            persist(state)
            # Wipe only the newly owned fixed-capacity block volume; no prior tenant data enters the guest.
            self.call('vol-wipe', state[role + 'VolumeKey'], '--pool', state['poolId'], '--algorithm', 'zero', timeout=900)
        self.call('vol-upload', state['rootVolumeKey'], self.config['baseImage'], '--pool', state['poolId'], timeout=900)
        user_data = {'users': [{'name': 'qa', 'lock_passwd': True, 'shell': '/bin/bash', 'sudo': False}],
                     'disable_root': True, 'ssh_pwauth': False, 'package_update': False,
                     'runcmd': [['install', '-d', '-m', '0755', '/opt/alphagsm-qa'],
                                ['install', '-d', '-m', '0755', '/opt/alphagsm-qa-tools'],
                                ['install', '-d', '-m', '0700', '/run/alphagsm-qa'],
                                ['systemctl', 'enable', '--now', 'qemu-guest-agent']]}
        user_path, metadata_path, seed = directory / 'user-data', directory / 'meta-data', directory / 'seed.iso'
        user_path.write_text('#cloud-config\n' + json.dumps(user_data))
        metadata_path.write_text('instance-id: ' + state['domainUUID'] + '\nlocal-hostname: qa-node\n')
        self.tool(['cloud-localds', str(seed), str(user_path), str(metadata_path)], timeout=60)
        if not seed.is_file() or seed.stat().st_size > SEED_BYTES:
            raise ValueError('cloud-init-seed-unavailable')
        self.call('vol-upload', state['seedVolumeKey'], str(seed), '--pool', state['poolId'])
        xml_path = directory / 'domain.xml'
        xml_path.write_text(domain_xml(state['domainUUID'], state['runId'], state['ownershipToken'], state['poolName'],
                                       state['rootVolumeName'], state['seedVolumeName'], manifest['limits'], self.emulator))
        self.call('define', str(xml_path))
        state['domainDefined'] = True
        persist(state)
        self._owned_domain(state)
        self.call('start', state['domainUUID'])

    def observe(self, manifest, state, lease_enforced=False):
        root, limits = self._owned_domain(state), manifest['limits']
        safe_devices = (not root.findall('devices/interface') and not root.findall('devices/filesystem') and
                        not root.findall('devices/hostdev') and not root.findall('devices/redirdev'))
        disks = root.findall('devices/disk')
        expected = {(state['poolName'], state[role + 'VolumeName']) for role in ('root', 'seed')}
        actual = {(disk.find('source').get('pool'), disk.find('source').get('volume')) for disk in disks if disk.find('source') is not None}
        mounts_ok = safe_devices and len(disks) == 2 and actual == expected
        for role in ('root', 'seed'):
            self._volume(state, role)
        processors = json.loads(self.call('qemu-monitor-command', state['domainUUID'], '{"execute":"query-cpus-fast"}'))['return']
        controls = self.cgroup_reader([item['thread-id'] for item in processors])
        cpu, memory = controls.get('cpu'), controls.get('memoryBytes')
        memory_limit = limits['memoryMiB'] * MIB
        result = {
            'cpu': {'requested': limits['cpu'], 'observed': cpu, 'status': 'enforced' if isinstance(cpu, (int, float)) and 0 < cpu <= limits['cpu'] and len(processors) == limits['cpu'] else 'unknown'},
            'memory': {'requested': memory_limit, 'observed': memory, 'status': 'enforced' if isinstance(memory, int) and 0 < memory <= memory_limit and root.findtext('memory') is not None else 'unknown'},
            'disk': {'requested': limits['diskMiB'] * MIB, 'observed': state['rootCapacity'] + state['seedCapacity'], 'status': 'enforced'},
            'processes': {'requested': limits['processes'], 'status': 'unknown'},
            'lease': {'requested': limits['leaseSeconds'], 'status': 'enforced' if lease_enforced else 'unknown'},
            'mounts': {'requested': 'owned-blocks-only', 'status': 'enforced' if mounts_ok else 'unknown'},
            'network': {'requested': 'none', 'observed': 'none' if safe_devices else 'unknown', 'status': 'enforced' if safe_devices else 'unknown'},
            'brokerGrants': {'requested': 'none', 'status': 'enforced' if mounts_ok else 'unknown'}}
        try:
            require_controls(set(manifest.get('mandatory', [])) | {'cpu', 'memory', 'disk', 'lease', 'mounts', 'network'}, result)
        except ValueError:
            self.execution['authorizedDomain'] = None
        else:
            self.execution['authorizedDomain'] = state['domainUUID']
        return result

    def agent(self, state, operation, arguments=None):
        value = {'execute': operation}
        if arguments is not None:
            value['arguments'] = arguments
        result = json.loads(self.call('qemu-agent-command', state['domainUUID'], '--timeout', '30', json.dumps(value)))
        if 'return' not in result:
            raise ValueError('guest-agent-operation-unavailable')
        return result['return']

    def wait_agent(self, state, seconds=120):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                self.agent(state, 'guest-ping')
                return
            except ValueError:
                time.sleep(1)
        raise ValueError('guest-agent-unavailable')

    def guest_exec(self, state, path, arguments, timeout=300):
        process = self.agent(state, 'guest-exec', {'path': path, 'arg': arguments, 'capture-output': False})
        process_id = process['pid']
        if not isinstance(process_id, int) or process_id < 1:
            raise ValueError('guest-command-unavailable')
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.agent(state, 'guest-exec-status', {'pid': process_id})
            if status.get('exited'):
                if status.get('exitcode') != 0:
                    raise ValueError('guest-command-failed')
                return
            time.sleep(.2)
        raise ValueError('guest-command-timeout')

    def transfer(self, state, role, source, expected_digest):
        if self.execution['authorizedDomain'] != state['domainUUID']:
            raise ValueError('unverified-vm-controls')
        if role not in GUEST_PATHS:
            raise ValueError('guest-input-role-denied')
        maximum = 512 * MIB if role == 'minecraft' else 256 * MIB
        with approved_file(source, expected_digest, maximum) as (file, approved_size):
            handle = self.agent(state, 'guest-file-open', {'path': GUEST_PATHS[role], 'mode': 'wb'})
            digest, sent = hashlib.sha256(), 0
            try:
                while True:
                    chunk = file.read(min(16384, approved_size + 1 - sent))
                    if not chunk:
                        break
                    sent += len(chunk)
                    if sent > approved_size:
                        raise ValueError('artifact-identity-mismatch')
                    digest.update(chunk)
                    result = self.agent(state, 'guest-file-write', {'handle': handle, 'buf-b64': base64.b64encode(chunk).decode('ascii')})
                    if result.get('count') != len(chunk):
                        raise ValueError('guest-transfer-incomplete')
            finally:
                self.agent(state, 'guest-file-close', {'handle': handle})
            if digest.hexdigest() != expected_digest:
                raise ValueError('artifact-identity-mismatch')
        self.guest_exec(state, '/usr/bin/chmod', ['0444' if role == 'minecraft' else '0555', GUEST_PATHS[role]])

    def report(self, state, budget=65536):
        if not 4096 <= budget <= 268435456:
            raise ValueError('invalid-report-budget')
        handle = self.agent(state, 'guest-file-open', {'path': '/run/alphagsm-qa/report.jsonl', 'mode': 'rb'})
        output = bytearray()
        try:
            while len(output) <= min(budget, 65536):
                result = self.agent(state, 'guest-file-read', {'handle': handle, 'count': min(16384, min(budget, 65536) + 1 - len(output))})
                chunk = base64.b64decode(result.get('buf-b64', ''), validate=True)
                if len(chunk) > 16384 or result.get('count') != len(chunk):
                    raise ValueError('guest-report-unavailable')
                output.extend(chunk)
                if result.get('eof') or not chunk:
                    break
        finally:
            self.agent(state, 'guest-file-close', {'handle': handle})
        if len(output) > min(budget, 65536):
            raise ValueError('guest-report-too-large')
        events = [json.loads(line) for line in output.decode('utf-8').splitlines()]
        allowed_steps = {'prerequisites', 'create', 'setup', 'start', 'status', 'query', 'info', 'logs', 'stop', 'shutdown', 'default-folder'}
        allowed_reasons = {'command-timeout', 'command-output-budget', 'candidate-command-failed',
                           'approved-java-version-unavailable', 'trusted-java-wrapper-not-executable',
                           'default-folder-not-used', 'minecraft-readiness-timeout', 'minecraft-shutdown-timeout',
                           'minecraft-status-invalid', 'minecraft-status-closed', 'guest-scenario-failed'}
        if len(events) > 32:
            raise ValueError('guest-report-unavailable')
        for event in events:
            if not isinstance(event, dict) or set(event) - {'step', 'status', 'reason'}:
                raise ValueError('guest-report-unavailable')
            if event.get('step') not in allowed_steps or event.get('status') not in {'completed', 'failed'}:
                raise ValueError('guest-report-unavailable')
            if 'reason' in event and event['reason'] not in allowed_reasons:
                raise ValueError('guest-report-unavailable')
        return events

    def destroy(self, state):
        self.execution['cleaning'] = True
        self.execution['authorizedDomain'] = None
        domain_id = _uuid(state['domainUUID'])
        if state['poolId'] != self.config['poolId']:
            raise ValueError('vm-ownership-denied')
        # UUIDs are used for every domain mutation. Reusable names never select a target.
        domains = self.call('list', '--all', '--uuid').splitlines()
        if domain_id in domains:
            self._owned_domain(state)
            if self.call('domstate', domain_id).strip() != 'shut off':
                self.call('destroy', domain_id)
            self.call('undefine', domain_id)
        pool = ET.fromstring(self.call('pool-dumpxml', state['poolId']))
        if pool.findtext('uuid') != state['poolId'] or pool.get('type') != 'logical':
            raise ValueError('vm-ownership-denied')
        names = self.call('vol-list', '--pool', state['poolId'], '--name').splitlines()
        for role in ('root', 'seed'):
            if state[role + 'VolumeName'] not in names:
                continue
            key = self.call('vol-key', state[role + 'VolumeName'], '--pool', state['poolId'])
            if state.get(role + 'VolumeKey') not in (None, key):
                raise ValueError('vm-volume-identity-unavailable')
            state[role + 'VolumeKey'] = key
            self._volume(state, role, enforce_limits=False)
            self.call('vol-delete', key, '--pool', state['poolId'])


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
