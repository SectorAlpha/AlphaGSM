"""Outer provider policy must precede candidate execution."""
import json
import xml.etree.ElementTree as ET
import pytest
from tests.unit_tests.core.test_control_qa_contract import manifest


def test_container_flags_deny_host_authority_and_bound_scratch():
    from core.qa.providers.container import create_arguments, controls_from_observation
    data=manifest()
    args=create_arguments(data,'sha256:'+'a'*64,observer='/trusted/busybox')
    assert '--privileged' not in args and '/var/run/docker.sock' not in ' '.join(args)
    for value in ['--read-only','--cap-drop=ALL','--security-opt=no-new-privileges',
                  '--network=none','--pids-limit=64','--user=65532:65532']:
        assert value in args
    assert 'HOME=/home/qa' in args
    assert any('size=268435456' in value and '/home/qa' in value for value in args)
    observations={'cpu':200000,'period':100000,'memory':1073741824,'pids':64,
                  'disk':268435456,'mounts':'private-tmpfs','network':'none'}
    controls=controls_from_observation(data, observations)
    assert all(controls[key]['status']=='enforced' for key in ['cpu','memory','disk','mounts','network'])
    observations['cpu']='max'
    assert controls_from_observation(data, observations)['cpu']['status']=='unknown'


def test_wsb_is_explicit_readonly_and_not_cpu_disk_proof():
    from core.qa.providers.windows_sandbox import configuration, support
    root=ET.fromstring(configuration(r'C:\QA & input',2048,network=False))
    assert root.findtext('Networking')=='Disable'
    assert root.findtext('MemoryInMB')=='2048'
    assert root.findtext('MappedFolders/MappedFolder/ReadOnly')=='true'
    assert root.findtext('MappedFolders/MappedFolder/HostFolder')==r'C:\QA & input'
    for field in ['ClipboardRedirection','PrinterRedirection','AudioInput','VideoInput','vGPU']:
        assert root.findtext(field)=='Disable'
    assert support('Core',True,True,'AMD64')['status']=='unsupported'
    assert support('Professional',False,True,'AMD64')['status']=='unsupported'
    assert support('Professional',True,True,'AMD64')['status']=='available'


def test_multipass_plan_has_pinned_image_and_no_mounts(tmp_path):
    from core.qa.providers.multipass import launch_arguments, observed_controls
    args=launch_arguments('qa-owned',tmp_path/'ubuntu.img',dict(cpu=4,memoryMiB=8192,diskMiB=81920))
    assert args[:2]==['multipass','launch']
    assert '--cpus' in args and '--memory' in args and '--disk' in args
    assert not any('mount' in x for x in args)
    assert str((tmp_path/'ubuntu.img').as_uri()) in args
    controls=observed_controls(dict(cpu=4,memoryMiB=8192,diskMiB=81920),
                               dict(cpu=4,memoryMiB=7900,diskMiB=81920))
    assert all(controls[k]['status']=='enforced' for k in ['cpu','memory','disk'])


def test_owned_registry_refuses_replacement_cleanup_and_symlinks(tmp_path):
    from core.qa.runs import Registry
    state=tmp_path/'registry'; registry=Registry(state)
    record=registry.reserve('qa-owned','container',60,now=100)
    assert record['providerId'] is None
    registry.attach('qa-owned','a'*64)
    with pytest.raises(ValueError):
        registry.attach('qa-owned','b'*64)
    assert registry.expired(now=161)[0]['providerId']=='a'*64
    with pytest.raises(ValueError):
        registry.reserve('../escape','container',60)
    linked=tmp_path/'linked'; linked.symlink_to(state,target_is_directory=True)
    with pytest.raises(ValueError):
        Registry(linked)


def test_qa_dispatch_preserves_legacy_server_names(capsys):
    from core.qa.cli import dispatch
    assert dispatch(['start']) is None
    assert dispatch(['capabilities'])==0
    value=json.loads(capsys.readouterr().out)
    assert value['schemaVersion']==1
    assert value['providers']==['container','libvirt','multipass','windows-sandbox']


def test_registry_creation_intent_can_recover_interrupted_attach(tmp_path, monkeypatch):
    from core.qa.runs import Registry
    from core.qa import supervisor
    from core.qa.providers import container
    registry=Registry(tmp_path/'private')
    record=registry.reserve('qa-orphan','container',60)
    assert len(record['ownershipToken'])==64
    calls=[]
    def command(*args):
        calls.append(args)
        if args[0]=='ps': return 'a'*64
        if args[0]=='inspect':
            return json.dumps([dict(Id='a'*64,Config=dict(Labels={
                'net.sector-alpha.qa':'qa-orphan','net.sector-alpha.qa-owner':record['ownershipToken']}))])
        return ''
    monkeypatch.setattr(container,'command',command)
    supervisor.cleanup(registry,'qa-orphan')
    assert registry.get('qa-orphan')['providerId']=='a'*64
    assert ('rm','-f','a'*64) in calls
    assert all('prune' not in call and 'purge' not in call for call in calls)


def test_windows_detection_reports_nonwindows_without_probing(monkeypatch):
    from core.qa.providers.windows_sandbox import detect_support
    import sys
    monkeypatch.setattr(sys,'platform','linux')
    def forbidden(*_,**__):
        raise AssertionError('must not probe Windows on Linux')
    assert detect_support(runner=forbidden)['status']=='unsupported'


def test_requested_controls_do_not_masquerade_as_effective_preflight(monkeypatch):
    from core.qa.supervisor import preflight
    from core.qa.events import Reporter
    import io
    output=io.StringIO()
    data=manifest();data['provider']='multipass'
    with pytest.raises(ValueError): preflight(data,Reporter(output,'qa-test'))
    event=json.loads(output.getvalue().splitlines()[0])
    assert event['controls']['cpu']['status']=='requested'
    assert event['controls']['disk']['status']=='requested'
    assert event['controls']['lease']['status']=='requested'


def test_observation_only_preflight_never_executes_candidate(tmp_path, monkeypatch):
    import io
    from core.qa import supervisor
    from core.qa.events import Reporter
    from core.qa.runs import Registry
    data=manifest(); data['game']='cli-smoke'
    registry=Registry(tmp_path/'private'); calls=[]
    monkeypatch.setattr(supervisor,'preflight',lambda *args: ('sha256:'+'a'*64,True))
    monkeypatch.setattr(supervisor,'prepare_observer',lambda *args: '/trusted/busybox')
    class Watcher:
        def wait(self,timeout): pass
    monkeypatch.setattr(supervisor,'_start_watcher',lambda *args: Watcher())
    def command(*args):
        calls.append(args)
        return 'a'*64 if args[0]=='create' else ''
    monkeypatch.setattr(supervisor.container,'command',command)
    monkeypatch.setattr(supervisor.container,'observe',lambda *args,**kwargs: {
        k:dict(status='enforced',requested=1,observed=1)
        for k in ['cpu','memory','disk','processes','mounts','network']})
    monkeypatch.setattr(supervisor,'cleanup',lambda registry,run_id: registry.finish(run_id))
    supervisor.run(data,registry,Reporter(io.StringIO(),data['runId']),execute_candidate=False)
    assert any(call[0]=='start' for call in calls)
    assert not any(call[0]=='exec' for call in calls)
    assert registry.get(data['runId'])['status']=='cleaned'


def test_unsupported_provider_run_records_requested_limits_without_engine(tmp_path,monkeypatch):
    import io
    from core.qa import supervisor
    from core.qa.events import Reporter
    from core.qa.runs import Registry
    data=manifest(); data['provider']='multipass'
    def forbidden(*args): raise AssertionError('unsupported VM must not access Docker')
    monkeypatch.setattr(supervisor.container,'command',forbidden)
    output=io.StringIO()
    with pytest.raises(ValueError,match='immutable-instance'):
        supervisor.run(data,Registry(tmp_path/'private'),Reporter(output,data['runId']))
    assert json.loads(output.getvalue().splitlines()[0])['controls']['disk']['status']=='requested'


def test_dead_lease_helper_cannot_certify_enforcement(tmp_path):
    from types import SimpleNamespace
    from core.qa.supervisor import _start_watcher
    with pytest.raises(ValueError,match='lease-helper-unavailable'):
        _start_watcher(SimpleNamespace(directory=tmp_path/'missing-record'),'qa-missing')


def test_engine_output_cap_applies_before_capture_allocation(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    if sys.platform != 'linux': pytest.skip('Linux QA adapter subprocess limit fixture')
    executable=tmp_path/'docker'
    executable.write_text('#!'+sys.executable+'\nimport os\nfor _ in range(65536): os.write(1,b"x"*4096)\n')
    executable.chmod(0o700)
    code='''import resource
resource.setrlimit(resource.RLIMIT_AS,(128*1024*1024,128*1024*1024))
from core.qa.providers.container import command
try: command('inspect','fixture')
except ValueError: pass
else: raise AssertionError('oversized response accepted')
'''
    env=dict(os.environ,PATH=str(tmp_path)+os.pathsep+os.environ['PATH'],PYTHONPATH=str(Path(__file__).resolve().parents[3]/'src'))
    result=subprocess.run([sys.executable,'-c',code],env=env,capture_output=True,text=True,timeout=20)
    assert result.returncode==0, 'Engine stream exceeded the observer process memory budget'


def _seed_runs(registry, prefix, count, *, cleaned=False):
    """Populate the history in one batch without thousands of durable commits."""
    first = prefix + '0000'
    sample = registry.reserve(first, 'container', 30, now=1)
    if cleaned:
        registry.finish(first)
        sample = registry.get(first)
    ids = (f'{prefix}{index:04d}' for index in range(1, count))
    with registry.connect() as connection:
        connection.executemany(
            'INSERT INTO runs (id, record) VALUES (?, ?)',
            ((run_id, json.dumps({**sample, 'runId': run_id})) for run_id in ids),
        )


def test_cleaned_history_never_hides_expired_live_records(tmp_path):
    from core.qa.runs import Registry
    registry = Registry(tmp_path / 'private')
    _seed_runs(registry, 'qa-a-', 1000, cleaned=True)
    registry.reserve('qa-z-expired', 'container', 30, now=1)
    registry.reserve('qa-a-1000', 'container', 30, now=1)
    registry.finish('qa-a-1000')
    with pytest.raises(ValueError, match='run-unavailable'):
        registry.get('qa-a-0000')
    assert [row['runId'] for row in registry.expired(now=100)] == ['qa-z-expired']
    records = registry.records()
    assert len(records) == 1000
    assert records[0]['runId'] == 'qa-z-expired'


def test_expired_reaper_paginates_without_history_limit(tmp_path):
    from core.qa.runs import Registry
    registry = Registry(tmp_path / 'private')
    _seed_runs(registry, 'qa-live-', 1003)
    expired = registry.iter_expired(now=100, page_size=73)
    assert [row['runId'] for row in expired] == [f'qa-live-{index:04d}' for index in range(1003)]


def test_static_observer_is_pinned_outside_candidate_rootfs(tmp_path):
    from core.qa.providers.observer import prepare_observer
    from core.qa.providers.container import create_arguments
    import hashlib
    binary=bytearray(64)
    binary[:7]=b'\x7fELF\x02\x01\x01';binary[16:18]=(2).to_bytes(2,'little')
    binary[18:20]=(62).to_bytes(2,'little');binary[52:54]=(64).to_bytes(2,'little')
    source=tmp_path/'trusted-busybox';source.write_bytes(binary);source.chmod(0o555)
    digest=hashlib.sha256(binary).hexdigest()
    sealed=prepare_observer(source,digest,tmp_path/'private')
    assert hashlib.sha256(sealed.read_bytes()).hexdigest()==digest
    args=create_arguments(manifest(),'sha256:'+'a'*64,observer=sealed)
    assert '--entrypoint=/qa-observer/busybox' in args and '--entrypoint=/bin/sleep' not in args
    assert any('dst=/qa-observer/busybox,readonly' in arg for arg in args)
    with pytest.raises(ValueError): prepare_observer(source,'0'*64,tmp_path/'private')
