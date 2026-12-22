"""Shared owned cleanup and independent lease helpers for QA providers."""
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from .providers import container
from .providers.libvirt import cleanup_record


def cleanup(registry, run_id):
    record = registry.get(run_id)
    if record['status'] == 'cleaned':
        return
    if record['provider'] == 'libvirt':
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


def start_watcher(registry, run_id):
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



