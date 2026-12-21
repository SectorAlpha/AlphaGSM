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
