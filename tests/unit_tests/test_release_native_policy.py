"""Native platform trust has no silent fallback after signing is required."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def implementation():
    path = ROOT / 'scripts/native_signing.py'
    assert path.is_file(), 'Reviewed free-first native signing policy is missing'
    spec = importlib.util.spec_from_file_location('native_signing_under_test',path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_macos_is_disclosed_while_windows_bootstrap_is_explicit():
    module = implementation()
    assert module.policy_mode('macos-aarch64',release=True) == 'unsigned-disclosed'
    assert module.policy_mode('windows-x86_64',release=True) == 'unsigned-bootstrap'
    assert module.policy_mode('linux-x86_64',release=True) == 'not-applicable'


def test_missing_required_publisher_or_provider_configuration_is_not_a_downgrade(tmp_path):
    module = implementation()
    with pytest.raises(ValueError,match='publisher'):
        module.require_signpath({'publisher':None}, {})
    with pytest.raises(ValueError,match='configuration'):
        module.require_signpath({'publisher':'CN=Approved Publisher'}, {})


def test_receipts_bind_native_status_to_final_binary_and_source(tmp_path):
    module = implementation()
    binary = tmp_path/'alphagsm';binary.write_bytes(b'accepted final bytes')
    receipt = module.receipt(binary,'macos-aarch64','a'*40,mode='unsigned-disclosed')
    import hashlib
    assert receipt == {'target':'macos-aarch64','revision':'a'*40,
                       'sha256':hashlib.sha256(binary.read_bytes()).hexdigest(),
                       'status':'unsigned-disclosed','provider':None}
    with pytest.raises(ValueError):
        module.receipt(binary,'macos-aarch64','a'*40,mode='authenticode')


def test_required_windows_verification_failure_cannot_emit_signed_receipt(tmp_path,monkeypatch):
    module = implementation()
    binary = tmp_path/'alphagsm.exe';binary.write_bytes(b'not signed')
    called=[]
    def failed(*args,**kwargs):
        called.append(args)
        raise RuntimeError('Native signature verification failed')
    monkeypatch.setattr(module,'verify_windows',failed)
    with pytest.raises(RuntimeError,match='verification'):
        module.receipt(binary,'windows-x86_64','a'*40,mode='signpath-required',publisher='CN=Approved Publisher')
    assert called


def test_windows_remote_signing_precedes_final_acceptance_and_receipts_are_separate():
    text = (ROOT/'.github/workflows/binary.yml').read_text()
    assert 'signpath/github-action-submit-signing-request@' in text
    assert text.index('signpath/github-action-submit-signing-request@') < text.index('Test isolated executable and full process lifecycle')
    assert 'native-trust-' in text and 'native-signing/' in text


def test_required_policy_interface_preserves_authentication_and_has_no_fallback():
    module = implementation()
    policy = module.policy_for('macos-aarch64')
    assert policy.native_mode == 'unsigned-disclosed'
    assert policy.require_provenance and policy.require_update_authentication
    with pytest.raises(module.SigningUnavailable):
        module.require_native_signing('windows-aarch64', mode='signpath-required', provider_ready=False)


def test_native_verifier_receives_trusted_product_version_and_architecture(tmp_path,monkeypatch):
    from subprocess import CompletedProcess
    module = implementation()
    binary = tmp_path/'alphagsm.exe';binary.write_bytes(b'fixture')
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        return CompletedProcess(args,0,'','')
    monkeypatch.setattr(module.subprocess,'run',run)
    module.verify_windows(binary,'CN=Approved Publisher',expected_version='0.1.0',expected_architecture='aarch64')
    assert calls[0][-4:] == ['-ExpectedVersion','0.1.0','-ExpectedArchitecture','aarch64']
