"""Restricted Docker CLI adapter; Docker authority stays in the outer supervisor."""
import json
from pathlib import Path
import re
import subprocess

from core.control.errors import ControlError
from core.control.runtime import _bounded_run


FULL_ID = re.compile(r'[0-9a-f]{64}')


def command(*args, discard_output=False):
    try:
        if discard_output:
            result = subprocess.run(['docker', *args], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=90, check=False)
        else:
            result = _bounded_run(['docker', *args], timeout=90)
        if result.returncode:
            raise ValueError('docker-operation-unavailable')
        return '' if discard_output else result.stdout.strip()
    except (ControlError, OSError, subprocess.SubprocessError) as error:
        raise ValueError('docker-operation-unavailable') from error


def create_arguments(manifest, image_id, ownership_token=None, observer=None):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise ValueError('immutable-image-required')
    if manifest['network'] != 'none':
        raise ValueError('network-policy-unsupported')
    if observer is None or not Path(observer).is_absolute() or any(c in str(observer) for c in ',\r\n'):
        raise ValueError('trusted-observer-required')
    limits = manifest['limits']
    labels = ['--label=net.sector-alpha.qa-owner=' + ownership_token] if ownership_token else []
    return ['docker', 'create', *labels, '--label=net.sector-alpha.qa=' + manifest['runId'],
            '--no-healthcheck', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--network=none', '--pids-limit=' + str(limits['processes']),
            '--cpus=' + str(limits['cpu']), '--memory=' + str(limits['memoryMiB']) + 'm',
            '--memory-swap=' + str(limits['memoryMiB']) + 'm', '--user=65532:65532',
            '--env', 'HOME=/home/qa', '--workdir=/home/qa', '--log-driver=none',
            '--tmpfs=/home/qa:rw,nosuid,nodev,noexec,size=' + str(limits['diskMiB'] * 1048576) + ',uid=65532,gid=65532',
            '--mount=type=bind,src=' + str(observer) + ',dst=/qa-observer/busybox,readonly',
            '--entrypoint=/qa-observer/busybox', image_id, 'sleep', str(limits['leaseSeconds'])]


def controls_from_observation(manifest, observation):
    limits = manifest['limits']
    result = {}
    comparisons = {'cpu': (limits['cpu'], None), 'memory': (limits['memoryMiB'] * 1048576, observation.get('memory')),
                   'disk': (limits['diskMiB'] * 1048576, observation.get('disk')),
                   'processes': (limits['processes'], observation.get('pids')),
                   'mounts': ('private-tmpfs', observation.get('mounts')),
                   'network': ('none', observation.get('network'))}
    quota, period = observation.get('cpu'), observation.get('period')
    if isinstance(quota, int) and isinstance(period, int) and period > 0:
        comparisons['cpu'] = (limits['cpu'], quota / period)
    for key, (requested, observed) in comparisons.items():
        result[key] = {'requested': requested, 'status': 'enforced' if requested == observed else 'unknown'}
        if observed is not None:
            result[key]['observed'] = observed
    result['brokerGrants'] = {'requested': 'none', 'observed': 'none', 'status': 'enforced'}
    return result


def inspect(container_id):
    if not FULL_ID.fullmatch(container_id):
        raise ValueError('immutable-container-required')
    values = json.loads(command('inspect', container_id))
    if len(values) != 1 or values[0].get('Id') != container_id:
        raise ValueError('container-identity-drift')
    return values[0]


def observe(manifest, container_id, observer=None):
    """Read effective cgroup v2 limits from trusted host procfs, not candidate stdout."""
    item = inspect(container_id)
    pid = item['State']['Pid']
    if not isinstance(pid, int) or pid < 1:
        raise ValueError('container-not-running')
    group = Path('/proc') / str(pid) / 'cgroup'
    rows = group.read_text().splitlines()
    unified = [row[3:] for row in rows if row.startswith('0::/')]
    if len(unified) != 1 or '..' in Path(unified[0]).parts:
        raise ValueError('cgroup-v2-unavailable')
    root = Path('/sys/fs/cgroup') / unified[0].lstrip('/')
    quota, period = (root / 'cpu.max').read_text().split()
    memory = (root / 'memory.max').read_text().strip()
    pids = (root / 'pids.max').read_text().strip()
    mountinfo = (Path('/proc') / str(pid) / 'mountinfo').read_text().splitlines()
    scratch = [row for row in mountinfo if row.split()[4] == '/home/qa']
    size = None
    if len(scratch) == 1 and ' - tmpfs ' in scratch[0]:
        match = re.search(r'(?:^|,)size=(\d+)k(?:,|$)', scratch[0].split(' - tmpfs ', 1)[1].split()[-1])
        if match:
            size = int(match[1]) * 1024
    host = item['HostConfig']
    mounts = item.get('Mounts', [])
    expected_bind = [mount for mount in mounts if mount.get('Type') == 'bind' and
                     mount.get('Destination') == '/qa-observer/busybox' and mount.get('RW') is False and
                     mount.get('Source') == str(observer)]
    no_extra_mounts = all(mount in expected_bind or (mount.get('Type') == 'tmpfs' and
                          mount.get('Destination') == '/home/qa') for mount in mounts)
    status = (Path('/proc') / str(pid) / 'status').read_text()
    kernel = dict(line.split(':', 1) for line in status.splitlines() if ':' in line)
    safe = (len(expected_bind) == 1 and no_extra_mounts and not host.get('Privileged') and
            host.get('ReadonlyRootfs') and host.get('CapDrop') == ['ALL'] and
            'no-new-privileges' in host.get('SecurityOpt', []) and
            kernel.get('NoNewPrivs', '').strip() == '1' and kernel.get('Seccomp', '').strip() == '2' and
            int(kernel.get('CapEff', '1').strip(), 16) == 0 and
            item.get('Config', {}).get('Healthcheck', {}).get('Test') == ['NONE'])
    values = {'cpu': int(quota) if quota.isdigit() else quota, 'period': int(period), 'memory': int(memory) if memory.isdigit() else memory, 'pids': int(pids) if pids.isdigit() else pids, 'disk': size, 'mounts': 'private-tmpfs' if safe else 'unknown', 'network': host.get('NetworkMode')}
    return controls_from_observation(manifest, values)


def cleanup(record):
    container_id = record['providerId']
    if not FULL_ID.fullmatch(container_id or ''):
        raise ValueError('immutable-container-required')
    # Exact ID plus owner label: never look up an arbitrary replacement by name.
    item = inspect(container_id)
    labels = item.get('Config', {}).get('Labels', {})
    if (labels.get('net.sector-alpha.qa') != record['runId'] or
            labels.get('net.sector-alpha.qa-owner') != record['ownershipToken']):
        raise ValueError('cleanup-ownership-denied')
    command('rm', '-f', container_id)
