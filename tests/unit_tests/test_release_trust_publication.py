"""Publication carries consumer-verifiable proof and truthful native trust status."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.unit_tests.test_release_publication import (
    VERSION, REVISION, ROOT, artifacts, implementation, FakeGitHub,
)


def proof_metadata(module, directory, tmp_path):
    metadata = tmp_path / 'metadata'
    metadata.mkdir()
    manifest = module.release_manifest(directory, VERSION, REVISION)
    (metadata / 'release-manifest.json').write_text(json.dumps(manifest))
    (metadata / 'release-manifest.sigstore.json').write_text('{"fixture":true}')
    return metadata


def accepted_fixture(manifest, bundle, *, expected_version, expected_target):
    assert json.loads(bundle) == {'fixture': True}
    record = json.loads(manifest)
    assert record['version'] == expected_version
    assert expected_target in record['targets']
    return SimpleNamespace(revision=record['revision'])


def test_publication_refuses_missing_proof_before_any_github_write(tmp_path):
    module = implementation()
    directory = artifacts(tmp_path)
    client = FakeGitHub(directory)
    with pytest.raises(ValueError, match='proof|metadata'):
        module.promote(directory, VERSION, REVISION, client)
    assert client.mutations == []


def test_disclosed_unsigned_macos_still_requires_generic_authenticity(tmp_path):
    module = implementation()
    manifest = module.release_manifest(artifacts(tmp_path), VERSION, REVISION)
    assert len(manifest['files']) == 30
    assert len(manifest['nativeSigning']) == 6
    for target in ('macos-aarch64', 'macos-x86_64'):
        assert manifest['nativeSigning'][target] == {'status': 'unsigned-disclosed', 'provider': None}
    assert manifest['nativeSigning']['windows-x86_64']['status'] == 'unsigned-bootstrap'


def test_proof_must_authenticate_the_exact_inventory_and_source(tmp_path):
    module = implementation()
    directory = artifacts(tmp_path)
    metadata = proof_metadata(module, directory, tmp_path)
    module.verify_release_set(directory, metadata, VERSION, REVISION, verifier=accepted_fixture)
    record = json.loads((metadata / 'release-manifest.json').read_text())
    record['revision'] = 'b' * 40
    (metadata / 'release-manifest.json').write_text(json.dumps(record))
    with pytest.raises(ValueError, match='source|manifest|revision'):
        module.verify_release_set(directory, metadata, VERSION, REVISION, verifier=accepted_fixture)


def test_failed_verification_or_extra_metadata_never_reaches_github(tmp_path):
    module = implementation()
    directory = artifacts(tmp_path)
    metadata = proof_metadata(module, directory, tmp_path)
    client = FakeGitHub(directory)

    def reject(*args, **kwargs):
        raise ValueError('Untrusted workflow')

    with pytest.raises(ValueError, match='Untrusted'):
        module.promote(directory, VERSION, REVISION, client, metadata=metadata, verifier=reject)
    assert client.mutations == []
    (metadata / 'private-profile.json').write_text('private')
    with pytest.raises(ValueError, match='metadata|proof'):
        module.verify_release_set(directory, metadata, VERSION, REVISION, verifier=accepted_fixture)


def test_proof_files_are_uploaded_and_rechecked_before_draft_promotion(tmp_path):
    module = implementation()
    directory = artifacts(tmp_path)
    metadata = proof_metadata(module, directory, tmp_path)
    client = FakeGitHub(directory)
    uploaded = {}
    original_upload = client.upload

    def upload(tag, paths):
        uploaded.update({path.name: path.read_bytes() for path in paths})
        original_upload(tag, paths)

    def download(_tag, destination):
        for name, data in uploaded.items():
            (destination / name).write_bytes(data)

    client.upload = upload
    client.download = download
    result = module.promote(directory, VERSION, REVISION, client, metadata=metadata, verifier=accepted_fixture)
    assert result['draft'] is False
    assert len(uploaded) == 32
    assert {'release-manifest.json', 'release-manifest.sigstore.json'} <= uploaded.keys()


def test_release_proof_survives_workflow_and_validation_has_no_signing_secrets():
    workflow = yaml.load((ROOT / '.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
    assert 'secrets' not in workflow['jobs']['validate']
    serialized = json.dumps(workflow['jobs']['publish'])
    assert 'bundle-path' in serialized and 'release-manifest.sigstore.json' in serialized


def test_runtime_images_get_digest_bound_provenance_from_trusted_sources():
    workflow = yaml.load((ROOT / '.github/workflows/build-runtime-family-images.yml').read_text(), Loader=yaml.BaseLoader)
    job = workflow['jobs']['build-runtime-images']
    assert job['permissions'].get('attestations') == 'write'
    assert job['permissions'].get('id-token') == 'write'
    attestation = next(step for step in job['steps'] if 'attest-build-provenance@' in step.get('uses', ''))
    assert 'digest' in attestation['with']['subject-digest']
    assert attestation['with']['push-to-registry'] == 'true'
