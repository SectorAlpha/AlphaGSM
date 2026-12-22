"""Executable VM policy contracts; no hypervisor or host installation is needed for unit tests."""
import base64
import hashlib
from pathlib import Path
import xml.etree.ElementTree as ET
import pytest

DOMAIN='c31dd12c-4455-4ade-8990-123456789abc'
POOL='a31dd12c-4455-4ade-8990-123456789abc'
TOKEN='a'*64
LIMITS=dict(cpu=4,memoryMiB=8192,diskMiB=81920,processes=128,leaseSeconds=120,logBytes=65536)


def test_vm_domain_uses_exact_uuid_owned_blocks_no_host_mounts_or_network():
    from core.qa.providers.libvirt import domain_xml
    xml=ET.fromstring(domain_xml(DOMAIN,'qa-vm',TOKEN,'qa-pool','qa-owned-root','qa-owned-seed',LIMITS))
    assert xml.findtext('uuid')==DOMAIN
    assert xml.attrib['type']=='kvm'
    assert xml.findtext('cputune/global_period')=='100000'
    assert xml.findtext('cputune/global_quota')=='400000'
    assert xml.findtext('memtune/hard_limit')=='8192'
    assert xml.findtext('memory')=='7680'
    assert xml.find('devices/interface') is None and xml.find('devices/filesystem') is None
    assert xml.find('devices/hostdev') is None
    assert [disk.find('source').attrib['volume'] for disk in xml.findall('devices/disk')]==['qa-owned-root','qa-owned-seed']
    assert xml.findall('devices/disk')[1].find('readonly') is not None
    assert xml.find('devices/channel/target').attrib['name']=='org.qemu.guest_agent.0'
    with pytest.raises(ValueError): domain_xml('foreign-name','qa-vm',TOKEN,'qa-pool','qa-owned-root','qa-owned-seed',LIMITS)


def test_vm_volume_is_fully_allocated_raw_with_bounded_capacity():
    from core.qa.providers.libvirt import volume_xml
    root=ET.fromstring(volume_xml('qa-owned-root',80*1024**3))
    assert root.findtext('allocation')==root.findtext('capacity')==str(80*1024**3)
    assert root.find('target/format').attrib['type']=='raw'
    with pytest.raises(ValueError): volume_xml('../foreign',1024)


def test_missing_kvm_denies_before_provider_mutation(tmp_path):
    from core.qa.providers.libvirt import LibvirtProvider
    def forbidden(*args,**kwargs): raise AssertionError('provider must not run without KVM')
    provider=LibvirtProvider(dict(poolId=POOL,baseImage=str(tmp_path/'base.raw'),baseSha256='a'*64),
                             runner=forbidden,host_facts=lambda:dict(kvm=False,tools=[],cpu=8,memoryMiB=16384))
    with pytest.raises(ValueError,match='virtualization-unavailable'):
        provider.preflight(dict(limits=LIMITS,network='none'))


def test_sparse_or_directory_pool_has_unknown_disk_limit_and_fails(tmp_path):
    from core.qa.providers.libvirt import LibvirtProvider
    def runner(argv,**kwargs):
        if argv[-2:]==['pool-dumpxml',POOL]:
            return f'<pool type="dir"><name>qa-pool</name><uuid>{POOL}</uuid><available>{200*1024**3}</available></pool>'
        return ''
    provider=LibvirtProvider(dict(poolId=POOL,baseImage=str(tmp_path/'base.raw'),baseSha256='a'*64),
                             runner=runner,host_facts=lambda:dict(kvm=True,tools=[],cpu=8,memoryMiB=16384))
    with pytest.raises(ValueError,match='disk-enforcement-unavailable'):
        provider.preflight(dict(limits=LIMITS,network='none'))


def test_candidate_transfer_requires_outer_observation_and_checksum(tmp_path):
    from core.qa.providers.libvirt import LibvirtProvider
    calls=[]
    provider=LibvirtProvider(dict(poolId=POOL,baseImage='/approved/base.raw',baseSha256='a'*64),runner=lambda *args,**kwargs:calls.append(args))
    artifact=tmp_path/'candidate';artifact.write_bytes(b'approved candidate')
    state=dict(domainUUID=DOMAIN,runId='qa-vm',ownershipToken=TOKEN,poolId=POOL)
    with pytest.raises(ValueError,match='unverified-vm-controls'):
        provider.transfer(state,'core',artifact,hashlib.sha256(artifact.read_bytes()).hexdigest())
    assert not calls


def test_foreign_uuid_or_nonce_blocks_destroy_and_volume_deletion():
    from core.qa.providers.libvirt import LibvirtProvider
    calls=[]
    def runner(argv,**kwargs):
        calls.append(argv)
        if 'list' in argv: return DOMAIN
        if 'dumpxml' in argv:
            return f'<domain><uuid>{DOMAIN}</uuid><metadata><run xmlns="urn:alphagsm:qa:1" id="qa-vm" nonce="foreign"/></metadata></domain>'
        raise AssertionError('unexpected provider call')
    provider=LibvirtProvider(dict(poolId=POOL,baseImage='/approved/base.raw',baseSha256='a'*64),runner=runner)
    state=dict(domainUUID=DOMAIN,runId='qa-vm',ownershipToken=TOKEN,poolId=POOL,
               rootVolumeName='qa-owned-root',seedVolumeName='qa-owned-seed',rootVolumeKey='/dev/qa/root',seedVolumeKey='/dev/qa/seed')
    with pytest.raises(ValueError,match='vm-ownership-denied'): provider.destroy(state)
    assert not any(any(command in argv for command in ['destroy','undefine','vol-delete']) for argv in calls)


def test_vm_registry_keeps_uuid_and_volume_identity_immutable(tmp_path):
    from core.qa.runs import Registry
    registry=Registry(tmp_path/'state');registry.reserve('qa-vm','libvirt',120)
    registry.attach('qa-vm',DOMAIN)
    registry.set_provider_state('qa-vm',dict(domainUUID=DOMAIN,poolId=POOL,rootVolumeKey='/dev/qa/owned'))
    with pytest.raises(ValueError): registry.set_provider_state('qa-vm',dict(domainUUID=DOMAIN,poolId=POOL,rootVolumeKey='/dev/qa/replaced'))
    assert registry.get('qa-vm')['providerState']['rootVolumeKey']=='/dev/qa/owned'


class ProviderFixture:
    """In-memory provider responses, never a live containment acceptance claim."""
    def __init__(self,tmp_path):
        import json
        self.json=json;self.directory=tmp_path;self.calls=[];self.volumes={};self.domain=None;self.guest={};self.handles={};self.running=False
        self.base=tmp_path/'base.raw';self.base.write_bytes(b'approved independent base');self.base.chmod(0o444)

    def run(self,argv,**kwargs):
        self.calls.append(argv)
        if argv[0]=='cloud-localds': Path(argv[1]).write_bytes(b'approved NoCloud seed fixture');return ''
        if argv[0]=='lvs':
            if '--select' in argv: return self.json.dumps({'report':[{'lv':[]}]})
            name=argv[-1].split('/')[-1];volume=self.volumes[name]
            return self.json.dumps({'report':[{'lv':[dict(lv_uuid='lvm-immutable-'+name,segtype='linear',lv_size=volume.findtext('capacity'),lv_name=name)]}]})
        assert argv[:3]==['virsh','--connect','qemu:///system']
        operation,args=argv[3],argv[4:]
        if operation=='pool-refresh': return ''
        if operation=='pool-dumpxml':
            return f'<pool type="logical"><name>qa-pool</name><uuid>{POOL}</uuid><available>{200*1024**3}</available><source><name>qa-vg</name></source></pool>'
        if operation=='capabilities': return '<capabilities><guest><arch name="x86_64"><domain type="kvm"/><emulator>/usr/bin/qemu-system-x86_64</emulator></arch></guest></capabilities>'
        if operation=='vol-create':
            volume=ET.fromstring(Path(args[-1]).read_text());volume.set('type','block');name=volume.findtext('name')
            ET.SubElement(volume,'key').text='/dev/qa-vg/'+name;self.volumes[name]=volume;return ''
        if operation=='vol-key': return '/dev/qa-vg/'+args[0]
        if operation=='vol-pool': return POOL
        if operation=='vol-dumpxml': return ET.tostring(self.volumes[args[0].split('/')[-1]],encoding='unicode')
        if operation in {'vol-wipe','vol-upload'}: return ''
        if operation=='define': self.domain=Path(args[0]).read_text();return ''
        if operation=='dumpxml': return self.domain
        if operation=='start': self.running=True;return ''
        if operation=='qemu-monitor-command': return self.json.dumps({'return':[{'thread-id':100+i} for i in range(4)]})
        if operation=='list': return ET.fromstring(self.domain).findtext('uuid') if self.domain else ''
        if operation=='domstate': return 'running' if self.running else 'shut off'
        if operation=='destroy': self.running=False;return ''
        if operation=='undefine': self.domain=None;return ''
        if operation=='vol-list': return '\n'.join(self.volumes)
        if operation=='vol-delete': del self.volumes[args[0].split('/')[-1]];return ''
        if operation=='qemu-agent-command':
            request=self.json.loads(args[-1]);kind=request['execute'];values=request.get('arguments',{})
            if kind=='guest-file-open':
                handle=len(self.handles)+1;self.handles[handle]=values['path'];self.guest[values['path']]=bytearray();result=handle
            elif kind=='guest-file-write':
                data=base64.b64decode(values['buf-b64']);self.guest[self.handles[values['handle']]].extend(data);result={'count':len(data)}
            elif kind=='guest-file-close': result={}
            elif kind=='guest-exec': result={'pid':7}
            elif kind=='guest-exec-status': result={'exited':True,'exitcode':0}
            else: result={}
            return self.json.dumps({'return':result})
        raise AssertionError('unexpected provider operation: '+operation)


def prepared_provider(tmp_path):
    from core.qa.providers.libvirt import LibvirtProvider
    fixture=ProviderFixture(tmp_path)
    provider=LibvirtProvider(dict(poolId=POOL,baseImage=str(fixture.base),baseSha256=hashlib.sha256(fixture.base.read_bytes()).hexdigest()),
                            runner=fixture.run,host_facts=lambda:dict(kvm=True,tools=[],cpu=8,memoryMiB=16384),
                            cgroup_reader=lambda tids:dict(cpu=4,memoryBytes=8192*1048576))
    manifest=dict(limits=LIMITS,network='none',mandatory=['cpu','memory','disk','lease','mounts','network'])
    provider.preflight(manifest)
    state=provider.plan(manifest,'qa-vm',TOKEN,DOMAIN)
    snapshots=[]
    provider.create(manifest,state,tmp_path/'owned',lambda state:snapshots.append(dict(state)))
    return fixture,provider,manifest,state,snapshots


def test_vm_create_observe_transfer_destroy_uses_only_owned_objects(tmp_path):
    fixture,provider,manifest,state,snapshots=prepared_provider(tmp_path)
    assert snapshots and all(snapshot['domainUUID']==DOMAIN for snapshot in snapshots)
    controls=provider.observe(manifest,state,lease_enforced=True)
    assert all(controls[key]['status']=='enforced' for key in manifest['mandatory'])
    candidate=tmp_path/'candidate';candidate.write_bytes(b'approved candidate executable')
    provider.transfer(state,'core',candidate,hashlib.sha256(candidate.read_bytes()).hexdigest())
    assert bytes(fixture.guest['/opt/alphagsm-qa/alphagsm'])==candidate.read_bytes()
    with pytest.raises(ValueError,match='guest-input-role-denied'): provider.transfer(state,'../../host',candidate,'0'*64)
    fixture.volumes['qa-other-owner']=ET.Element('volume')
    provider.destroy(state)
    assert list(fixture.volumes)==['qa-other-owner']
    assert all(argv[4]==DOMAIN for argv in fixture.calls if len(argv)>4 and argv[3] in {'start','destroy','undefine'})
    assert not any('--remove-all-storage' in argv or 'pool-delete' in argv for argv in fixture.calls)


def test_vm_unknown_effective_cpu_denies_candidate_transfer(tmp_path):
    fixture,provider,manifest,state,_=prepared_provider(tmp_path)
    provider.cgroup_reader=lambda tids:dict(cpu=None,memoryBytes=8192*1048576)
    assert provider.observe(manifest,state,lease_enforced=True)['cpu']['status']=='unknown'
    artifact=tmp_path/'candidate';artifact.write_bytes(b'candidate')
    with pytest.raises(ValueError,match='unverified-vm-controls'):
        provider.transfer(state,'core',artifact,hashlib.sha256(artifact.read_bytes()).hexdigest())
    assert not fixture.guest
    provider.destroy(state)


def test_vm_replacement_lvm_uuid_blocks_volume_deletion(tmp_path):
    fixture,provider,manifest,state,_=prepared_provider(tmp_path)
    provider.observe(manifest,state,lease_enforced=True)
    state['rootVolumeUUID']='foreign-volume-uuid'
    with pytest.raises(ValueError,match='vm-volume-identity-unavailable'): provider.destroy(state)
    assert len(fixture.volumes)==2
    assert not any(len(argv)>3 and argv[3]=='vol-delete' for argv in fixture.calls)


def test_guest_minecraft_scenario_carries_default_folder_and_canonical_flow():
    import importlib.machinery
    import importlib.util
    import os
    if os.name!='posix': pytest.skip('Linux guest tester resource')
    source=Path(__file__).resolve().parents[3]/'src/core/qa/guest/minecraft_scenario.py.txt'
    loader=importlib.machinery.SourceFileLoader('qa_guest_scenario',str(source))
    spec=importlib.util.spec_from_loader(loader.name,loader);module=importlib.util.module_from_spec(spec);loader.exec_module(module)
    plan=module.command_plan()
    assert [stage for stage,_ in plan]==['create','setup','start','status','query','info','logs','stop']
    assert plan[1][1]==['qa-minecraft','setup','-n','-l','25565','-u','file:///opt/alphagsm-qa/minecraft_server.jar']
    assert str(module.HOME)=='/home/qa'
