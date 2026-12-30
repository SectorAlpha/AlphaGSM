"""Real OCI-attached Sigstore provenance through the runtime image verifier's production path.

The fixtures are exact GHCR responses for GitHub's public ``actions/actions-runner``
image, whose provenance is pushed by ``actions/attest-build-provenance`` exactly as
AlphaGSM's runtime image workflow does. Discovery, digest checks and the statement
policy run unchanged; only the registry transport is replaced by the recorded bytes,
and the trust policy names that image's real signer instead of AlphaGSM's.
"""
import base64
import copy
import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip('sigstore')

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'tests/fixtures/oci-runtime-trust'
REPOSITORY = 'actions/actions-runner'
IMAGE_DIGEST = 'sha256:c42d2486c3e48af611257202bf1616cceaa916d5b56d5a1c84a5a138d206e84f'
BUNDLE_MANIFEST = 'sha256:11b4a7551a51c77777c0fea737b406f963d5e0229edfbe827b57e0cee3617992'
BUNDLE_BLOB = 'sha256:71720b355b5f855247e4b833d81a5f5edf134064712f07ed0d5d5f0a58adeae5'


def load_module():
    spec = importlib.util.spec_from_file_location('image_trust_compat', ROOT / 'src/core/image_trust.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def image_trust():
    return load_module()


def runner_policy(image_trust):
    policy = dict(image_trust.load_policy())
    policy.update(namespace='actions', imageName='{family}', families=['actions-runner'],
                  repository='actions/runner', workflow='.github/workflows/release.yml',
                  branch='refs/heads/releases/m339')
    return policy


def recorded(responses=None):
    base = '/v2/' + REPOSITORY
    paths = {
        base + '/manifests/' + IMAGE_DIGEST: (FIXTURE / 'image-index.json').read_bytes(),
        base + '/manifests/' + IMAGE_DIGEST.replace(':', '-'): (FIXTURE / 'referrers.json').read_bytes(),
        base + '/manifests/' + BUNDLE_MANIFEST: (FIXTURE / 'bundle-manifest.json').read_bytes(),
        base + '/blobs/' + BUNDLE_BLOB: (FIXTURE / 'provenance.sigstore.json').read_bytes(),
    }
    paths.update(responses or {})

    def fetch(path, _accept, _token):
        return paths[path]
    return fetch


def verify(image_trust, policy, fetch=None):
    return image_trust.verify_image('ghcr.io/' + REPOSITORY + '@' + IMAGE_DIGEST, fetch=fetch or recorded(),
                                    token=lambda _name: 'recorded', policy=policy)


@pytest.mark.timeout(90)
def test_real_oci_attached_provenance_verifies_with_the_maintained_verifier(image_trust):
    result = verify(image_trust, runner_policy(image_trust))
    assert result.pinned == 'ghcr.io/' + REPOSITORY + '@' + IMAGE_DIGEST
    assert len(result.source_commit) == 40


@pytest.mark.timeout(90)
def test_the_alphagsm_policy_rejects_another_projects_genuine_provenance(image_trust):
    policy = runner_policy(image_trust)
    policy.update(repository='SectorAlpha/AlphaGSM', workflow='.github/workflows/build-runtime-family-images.yml',
                  branch='refs/heads/master')
    with pytest.raises(image_trust.ImageTrustError, match='No verified'):
        verify(image_trust, policy)


@pytest.mark.timeout(90)
@pytest.mark.parametrize('mutation', ['signature', 'payload'])
def test_changed_evidence_with_matching_registry_digests_is_rejected(image_trust, mutation):
    # Recompute every digest along the chain so only the Sigstore check can catch the change.
    import hashlib
    bundle = json.loads((FIXTURE / 'provenance.sigstore.json').read_bytes())
    if mutation == 'signature':
        bundle['dsseEnvelope']['signatures'][0]['sig'] = base64.b64encode(b'invalid').decode()
    else:
        statement = json.loads(base64.b64decode(bundle['dsseEnvelope']['payload']))
        statement['predicate']['buildDefinition']['resolvedDependencies'][0]['digest']['gitCommit'] = '0' * 40
        bundle['dsseEnvelope']['payload'] = base64.b64encode(json.dumps(statement).encode()).decode()
    blob = json.dumps(bundle).encode()
    blob_digest = 'sha256:' + hashlib.sha256(blob).hexdigest()
    manifest = json.loads((FIXTURE / 'bundle-manifest.json').read_bytes())
    manifest['layers'][0].update(digest=blob_digest, size=len(blob))
    manifest_bytes = json.dumps(manifest).encode()
    manifest_digest = 'sha256:' + hashlib.sha256(manifest_bytes).hexdigest()
    listing = copy.deepcopy(json.loads((FIXTURE / 'referrers.json').read_bytes()))
    listing['manifests'][0].update(digest=manifest_digest, size=len(manifest_bytes))
    base = '/v2/' + REPOSITORY
    fetch = recorded({base + '/manifests/' + IMAGE_DIGEST.replace(':', '-'): json.dumps(listing).encode(),
                      base + '/manifests/' + manifest_digest: manifest_bytes, base + '/blobs/' + blob_digest: blob})
    with pytest.raises(image_trust.ImageTrustError, match='No verified'):
        verify(image_trust, runner_policy(image_trust), fetch)
