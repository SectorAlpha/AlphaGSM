"""Cold, no-network guest tester validation on disposable GitHub Docker, not KVM acceptance."""
import io
import json
import os
from pathlib import Path
import pytest

from core.control.runtime import _bounded_run
from core.qa.events import Reporter
from core.qa.providers.container import command

pytestmark = pytest.mark.backend_integration


def test_real_minecraft_tester_uses_no_network_and_default_qa_home():
    if os.environ.get('ALPHAGSM_RUN_QA_MINECRAFT_TESTER') != '1':
        pytest.skip('Explicit disposable GitHub tester opt-in required')
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    image = command('image','inspect','alphagsm-qa-minecraft-tester','--format','{{.Id}}')
    identity = command('create','--network=none','--read-only','--cpus=2','--memory=4g','--memory-swap=4g',
                       '--pids-limit=256','--cap-drop=ALL','--cap-add=SETUID','--cap-add=SETGID',
                       '--cap-add=CHOWN','--cap-add=DAC_OVERRIDE','--security-opt=no-new-privileges',
                       '--tmpfs=/home/qa:rw,nosuid,nodev,size=2g,uid=10001,gid=10001',
                       '--tmpfs=/opt/alphagsm-qa-tools:rw,exec,nosuid,nodev,size=1m,mode=0755',
                       '--tmpfs=/run/alphagsm-qa:rw,nosuid,nodev,noexec,size=1m,mode=0700',
                       '--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777', image)
    evidence = io.StringIO(); report = Reporter(evidence,'qa-offline-minecraft-tester')
    report.emit('preflight',provider='libvirt',decision='unsupported',reason='functional-tester-only-no-kvm-proof')
    report.emit('image.proof',status='local-build')
    try:
        result = _bounded_run(['docker','start','--attach',identity],timeout=1200)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        for event in events:
            assert set(event) <= {'step','status','reason'}
            report.emit('access.check',resource='qa-minecraft',operation=event['step'],
                        decision='allowed' if event['status']=='completed' else 'denied',reason=event.get('reason','offline-guest-tester'))
        assert result.returncode == 0, 'Cold offline guest tester failed; inspect bounded step evidence'
        assert events[-1] == {'step':'shutdown','status':'completed'}
        for step in ['create','setup','default-folder','start','status','query','info','logs','stop','shutdown']:
            assert {'step':step,'status':'completed'} in events
    finally:
        command('rm','-f',identity,discard_output=True)
        output = Path(os.environ['ALPHAGSM_QA_REPORT_DIR']);output.mkdir(parents=True,exist_ok=True)
        (output/'offline-minecraft-tester.jsonl').write_text(evidence.getvalue())
