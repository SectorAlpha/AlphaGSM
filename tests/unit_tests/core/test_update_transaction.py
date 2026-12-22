"""Native image binding and actual cross-process updater transaction races."""
import hashlib
import ctypes
import importlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


def transaction():
    assert importlib.util.find_spec('core.update_transaction') is not None, 'Guarded updater transaction is missing'
    return importlib.import_module('core.update_transaction')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def test_running_image_matches_the_actual_native_interpreter():
    module = transaction()
    expected = Path(sys.executable).resolve(strict=True)
    if sys.platform == 'darwin':
        dyld = ctypes.CDLL(None)
        dyld._dyld_get_image_name.argtypes = [ctypes.c_uint32]
        dyld._dyld_get_image_name.restype = ctypes.c_char_p
        mapped = Path(os.fsdecode(dyld._dyld_get_image_name(0))).resolve(strict=True)
        mapped_info = mapped.stat()
        identity = module._darwin_mapped_identity()
        assert identity == (mapped_info.st_dev & 0xffffffff, mapped_info.st_ino)
        expected_info = expected.stat()
        if identity != (expected_info.st_dev & 0xffffffff, expected_info.st_ino):
            # Framework Python reports its launcher, a different file. Reject
            # that source interpreter; actual frozen-image acceptance runs in CI.
            with pytest.raises(ValueError, match='running|identity'):
                module.running_image_sha256()
            return
    observed = module.running_image_sha256()
    assert observed == module.file_sha256(expected)


def test_image_identity_cannot_be_rebound_to_a_replaced_path(monkeypatch, tmp_path):
    module = transaction()
    changed = tmp_path/'different-installed-image'
    changed.write_bytes(b'newer image C')
    monkeypatch.setattr(module.sys, 'executable', str(changed))
    with pytest.raises(ValueError, match='running|identity'):
        module.running_image_sha256()


@pytest.mark.timeout(25)
def test_real_process_lock_rejects_overlap_and_late_A_to_B_after_C(tmp_path):
    module = transaction()
    target, b, c = (tmp_path/name for name in ('installed','B','C'))
    target.write_bytes(b'A')
    b.write_bytes(b'B')
    c.write_bytes(b'C')
    ready, release = tmp_path/'ready', tmp_path/'release'
    script = '''
import sys, time
from pathlib import Path
args = sys.argv[1:]
sys.argv = ['helper', '--_complete-self-update']
from core.update_transaction import guarded_installation
import hashlib
target, candidate, ready, release = map(Path, args)
sha = lambda value: hashlib.sha256(value).hexdigest()
with guarded_installation(target, sha(b'A'), candidate, sha(b'C')):
    ready.write_text('locked')
    deadline = time.monotonic()+15
    while not release.exists():
        if time.monotonic()>deadline:
            raise RuntimeError('parent never released test process')
        time.sleep(0.02)
    candidate.replace(target)
'''
    root = Path(__file__).resolve().parents[3]
    env = {**os.environ, 'PYTHONPATH':str(root/'src'), 'ALPHAGSM_CONFIG_LOCATION':str(tmp_path/'missing.conf')}
    process = subprocess.Popen([sys.executable,'-c',script,str(target),str(c),str(ready),str(release)],
                               cwd=tmp_path,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline = time.monotonic()+10
        while not ready.exists() and process.poll() is None and time.monotonic()<deadline:
            time.sleep(0.02)
        assert ready.exists(), process.communicate(timeout=1)
        with pytest.raises((TimeoutError, ValueError), match='busy|progress'):
            with module.guarded_installation(target,digest(b'A'),b,digest(b'B')):
                pytest.fail('a second process entered a locked installation')
        assert target.read_bytes() == b'A'
        release.write_text('go')
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, stdout+stderr
        assert target.read_bytes() == b'C'
        with pytest.raises(ValueError, match='changed'):
            with module.guarded_installation(target,digest(b'A'),b,digest(b'B')):
                b.replace(target)
        assert target.read_bytes() == b'C' and b.read_bytes() == b'B'
        assert any(path.name.endswith('.lock') for path in tmp_path.iterdir())
    finally:
        release.touch()
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)
