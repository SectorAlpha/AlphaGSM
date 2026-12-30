"""Native Sandbox launch is gated before invoking an installer profile."""
import hashlib
from pathlib import Path
import pytest


def test_windows_launch_denies_unsupported_host_before_touching_input(tmp_path,monkeypatch):
    from core.qa.providers import windows_sandbox as wsb
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='unsupported',reason='windows-host-required'))
    with pytest.raises(ValueError,match='sandbox-prerequisites-unavailable'):
        wsb.launch(tmp_path/'missing','AlphaGSM.exe','a'*64,'b'*40,2048)


def test_windows_launch_requires_expected_signature_and_artifact_identity(tmp_path,monkeypatch):
    from core.qa.providers import windows_sandbox as wsb
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'fixture')
    digest=hashlib.sha256(artifact.read_bytes()).hexdigest();launches=[]
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',lambda path:'c'*40)
    monkeypatch.setattr(wsb,'launch_profile',lambda path: launches.append(path))
    with pytest.raises(ValueError,match='artifact-signature-denied'):
        wsb.launch(source,artifact.name,digest,'b'*40,2048)
    assert not launches


def test_windows_launch_verifies_publisher_on_the_sealed_snapshot_not_the_mutable_input(tmp_path,monkeypatch):
    """A swapped-in signed original must not authorize the unsigned bytes Sandbox would launch."""
    from core.qa.providers import windows_sandbox as wsb
    signed,unsigned=b'signed-by-approved-publisher',b'approved-digest-but-unsigned'
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(unsigned)
    digest=hashlib.sha256(unsigned).hexdigest();profiles=tmp_path/'profiles';verified=[];launches=[]
    def racing_verifier(path):
        path=Path(path);verified.append(path)
        if path.resolve()==artifact.resolve():
            # The mutable input briefly presents signed bytes only while its signature is checked.
            artifact.write_bytes(signed);thumbprint='b'*40;artifact.write_bytes(unsigned);return thumbprint
        return 'b'*40 if path.read_bytes()==signed else 'c'*40
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',racing_verifier)
    monkeypatch.setattr(wsb,'launch_profile',lambda path: launches.append(path))
    with pytest.raises(ValueError,match='artifact-signature-denied'):
        wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=profiles)
    assert not launches
    assert verified and profiles.resolve() in verified[-1].resolve().parents
    assert list(profiles.iterdir())==[] and artifact.read_bytes()==unsigned


def test_windows_launch_passes_only_the_readonly_sealed_copy_to_the_verifier(tmp_path,monkeypatch):
    import os
    import stat
    from core.qa.providers import windows_sandbox as wsb
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'fixture')
    digest=hashlib.sha256(b'fixture').hexdigest();profiles=tmp_path/'profiles';verified=[];launched=[]
    def verifier(path):
        path=Path(path);verified.append((path,path.read_bytes(),os.name=='nt' and 0o444 or stat.S_IMODE(path.stat().st_mode)));return 'b'*40
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',verifier)
    monkeypatch.setattr(wsb,'launch_profile',lambda path: launched.append(Path(path).read_text()))
    result=wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=profiles)
    sealed=profiles/(result['profileId']+'-input')/artifact.name
    assert [entry[0].resolve() for entry in verified]==[sealed.resolve()]
    assert verified[0][1]==b'fixture' and verified[0][2]==0o444
    assert str(sealed.parent) in launched[0]
    wsb.cleanup_profile(result['profileId'],profile_directory=profiles)
    assert artifact.read_bytes()==b'fixture'


def test_windows_launch_rejects_a_sealed_snapshot_changed_during_signature_check(tmp_path,monkeypatch):
    import os
    from core.qa.providers import windows_sandbox as wsb
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'fixture')
    digest=hashlib.sha256(b'fixture').hexdigest();profiles=tmp_path/'profiles';launches=[]
    def mutating_verifier(path):
        os.chmod(path,0o644);Path(path).write_bytes(b'swapped');return 'b'*40
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',mutating_verifier)
    monkeypatch.setattr(wsb,'launch_profile',lambda path: launches.append(path))
    with pytest.raises(ValueError):
        wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=profiles)
    assert not launches and list(profiles.iterdir())==[]


def test_windows_launch_profile_keeps_installer_readonly_and_reports_unknown_quotas(tmp_path,monkeypatch):
    from core.qa.providers import windows_sandbox as wsb
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'fixture')
    digest=hashlib.sha256(artifact.read_bytes()).hexdigest();observed=[]
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',lambda path:'b'*40)
    monkeypatch.setattr(wsb,'launch_profile',lambda path: observed.append(Path(path).read_text()))
    result=wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=tmp_path/'profiles')
    assert result['status']=='launched' and result['controls']['cpu']['status']=='unknown'
    assert result['controls']['disk']['status']=='unknown' and result['controls']['memory']['status']=='requested'
    assert '<ReadOnly>true</ReadOnly>' in observed[0] and '<ClipboardRedirection>Disable</ClipboardRedirection>' in observed[0]
    assert '<Networking>Disable</Networking>' in observed[0]


def test_native_tool_output_is_bounded_without_unix_pipe_selectors():
    import sys
    from core.qa.process import bounded_tool
    with pytest.raises(ValueError,match='tool-output-unavailable'):
        bounded_tool([sys.executable,'-c','import os\nfor _ in range(4096): os.write(1,b"x"*4096)'],budget=1024)
    with pytest.raises(ValueError,match='tool-output-unavailable'):
        bounded_tool([sys.executable,'-c','import time;time.sleep(60)'],timeout=.1)


def test_native_cleanup_targets_only_recorded_profile_snapshot(tmp_path,monkeypatch):
    from core.qa.providers import windows_sandbox as wsb
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'fixture')
    digest=hashlib.sha256(artifact.read_bytes()).hexdigest()
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',lambda path:'b'*40)
    monkeypatch.setattr(wsb,'launch_profile',lambda path:None)
    profiles=tmp_path/'profiles'
    result=wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=profiles)
    wsb.cleanup_profile(result['profileId'],profile_directory=profiles)
    assert artifact.read_bytes()==b'fixture'
    assert list(profiles.iterdir())==[]
    with pytest.raises(ValueError): wsb.cleanup_profile('../foreign',profile_directory=profiles)


def test_windows_capability_output_limit_is_a_structured_unsupported_result(monkeypatch):
    import sys
    from core.qa.providers.windows_sandbox import detect_support
    monkeypatch.setattr(sys,'platform','win32')
    def limited(_): raise ValueError('tool-output-unavailable')
    assert detect_support(runner=limited)==dict(status='unsupported',reason='windows-capability-evidence-unavailable')


def test_windows_launch_failed_cleanup_does_not_mask_the_rejection(tmp_path,monkeypatch):
    from core.qa.providers import windows_sandbox as wsb
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'fixture')
    digest=hashlib.sha256(artifact.read_bytes()).hexdigest();profiles=tmp_path/'profiles'
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',lambda path:'b'*40)
    def failed_launch(path):
        raise ValueError('sandbox-launch-failed')
    def locked_snapshot(path,*args,**kwargs):
        raise PermissionError('installer image still locked')
    monkeypatch.setattr(wsb,'launch_profile',failed_launch)
    monkeypatch.setattr('shutil.rmtree',locked_snapshot)
    with pytest.raises(ValueError,match='sandbox-launch-failed') as failure:
        wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=profiles)
    # The other generated files are still removed, and the cleanup failure stays visible.
    assert not list(profiles.glob('qa-native-*.wsb')) and not list(profiles.glob('qa-native-*.json'))
    if hasattr(BaseException,'add_note'):  # Python 3.11+
        assert any('installer image still locked' in note for note in failure.value.__notes__)


def test_installer_bytes_are_read_in_binary_mode_on_windows(tmp_path,monkeypatch):
    # Without O_BINARY the Windows C runtime opens descriptors in text mode, turning CRLF into
    # LF and stopping at 0x1A, so a real installer's digest could never match.
    import os
    from core.qa.providers import windows_sandbox as wsb
    from core.qa.providers import libvirt
    binary_flag = 0o100000  # harmless on Linux (O_LARGEFILE); stands in for Windows O_BINARY
    monkeypatch.setattr(os,'O_BINARY',binary_flag,raising=False)
    opened = []
    real_open = os.open
    def recording_open(path, flags, *args):
        opened.append((str(path), flags))
        return real_open(path, flags, *args)
    monkeypatch.setattr(os,'open',recording_open)
    source=tmp_path/'input';source.mkdir();artifact=source/'AlphaGSM.exe';artifact.write_bytes(b'MZ\r\n\x1a\x00payload')
    digest=hashlib.sha256(artifact.read_bytes()).hexdigest()
    monkeypatch.setattr(wsb,'detect_support',lambda:dict(status='available'))
    monkeypatch.setattr(wsb,'signature_thumbprint',lambda path:'b'*40)
    monkeypatch.setattr(wsb,'launch_profile',lambda path:None)
    wsb.launch(source,artifact.name,digest,'b'*40,2048,profile_directory=tmp_path/'profiles')
    libvirt.hash_file(artifact, digest, 1024)
    reads = [flags for path, flags in opened if path == str(artifact)]
    assert reads and all(flags & binary_flag for flags in reads)
