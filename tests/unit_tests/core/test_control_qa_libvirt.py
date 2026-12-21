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
