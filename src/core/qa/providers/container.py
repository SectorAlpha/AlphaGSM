"""Restricted Docker CLI adapter; Docker authority stays in the outer supervisor."""
import json
from pathlib import Path
import re
import subprocess


FULL_ID = re.compile(r'[0-9a-f]{64}')


def command(*args):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=90, check=False)
    if result.returncode or len(result.stdout) > 1048576:
        raise ValueError('docker-operation-unavailable')
    return result.stdout.strip()


def create_arguments(manifest, image_id, ownership_token=None):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise ValueError('immutable-image-required')
    if manifest['network'] != 'none':
        raise ValueError('network-policy-unsupported')
    limits = manifest['limits']
    labels = ['--label=net.sector-alpha.qa-owner=' + ownership_token] if ownership_token else []
    return ['docker', 'create', *labels, '--label=net.sector-alpha.qa=' + manifest['runId'],
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--network=none', '--pids-limit=' + str(limits['processes']),
            '--cpus=' + str(limits['cpu']), '--memory=' + str(limits['memoryMiB']) + 'm',
            '--memory-swap=' + str(limits['memoryMiB']) + 'm', '--user=65532:65532',
            '--env', 'HOME=/home/qa', '--workdir=/home/qa', '--log-driver=none',
            '--tmpfs=/home/qa:rw,nosuid,nodev,noexec,size=' + str(limits['diskMiB'] * 1048576) + ',uid=65532,gid=65532',
            '--entrypoint=/bin/sleep', image_id, str(limits['leaseSeconds'])]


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
        result[key] = dict(requested=requested, status='enforced' if requested == observed else 'unknown')
        if observed is not None:
            result[key]['observed'] = observed
    result['brokerGrants'] = dict(requested='none', observed='none', status='enforced')
    return result


def inspect(container_id):
    if not FULL_ID.fullmatch(container_id):
        raise ValueError('immutable-container-required')
    values = json.loads(command('inspect', container_id))
    if len(values) != 1 or values[0].get('Id') != container_id:
        raise ValueError('container-identity-drift')
    return values[0]


def observe(manifest, container_id):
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
    safe = (not host.get('Privileged') and host.get('ReadonlyRootfs') and
            host.get('CapDrop') == ['ALL'] and not item.get('Mounts') and
            'no-new-privileges' in host.get('SecurityOpt', []))
    # Docker reports tmpfs in Mounts on some releases; allow only the private scratch.
    mounts = item.get('Mounts', [])
    if mounts and all(m.get('Type') == 'tmpfs' and m.get('Destination') == '/home/qa' for m in mounts):
        safe = (not host.get('Privileged') and host.get('ReadonlyRootfs') and
                host.get('CapDrop') == ['ALL'] and 'no-new-privileges' in host.get('SecurityOpt', []))
    values = dict(cpu=int(quota) if quota.isdigit() else quota, period=int(period),
                  memory=int(memory) if memory.isdigit() else memory,
                  pids=int(pids) if pids.isdigit() else pids, disk=size,
                  mounts='private-tmpfs' if safe else 'unknown', network=host.get('NetworkMode'))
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
