"""Real Sigstore compatibility evidence, deliberately separate from injected unit tests."""
import base64
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip('sigstore')
from sigstore.models import Bundle
from sigstore.verify import Verifier
from sigstore.verify.policy import Identity
from sigstore.errors import VerificationError

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT/'tests/fixtures/release-trust'
IDENTITY = 'https://github.com/github/artifact-attestations-workflows/.github/workflows/attest.yml@09b495c3f12c7881b3cc17209a327792065c1a1d'
ISSUER = 'https://token.actions.githubusercontent.com'


def policy():
    return Identity(identity=IDENTITY, issuer=ISSUER)


@pytest.fixture(scope='module')
def verifier():
    return Verifier.production()


@pytest.mark.timeout(90)
def test_archived_public_dsse_verifies_with_official_library(verifier):
    bundle = Bundle.from_json((FIXTURE/'upstream.sigstore.json').read_bytes())
    media, payload = verifier.verify_dsse(bundle, policy())
    assert media == 'application/vnd.in-toto+json'
    subjects = json.loads(payload)['subject']
    assert subjects[0]['digest']['sha256'] == hashlib.sha256((FIXTURE/'upstream.whl').read_bytes()).hexdigest()


@pytest.mark.timeout(90)
@pytest.mark.parametrize('mutation', ['signature', 'payload', 'proof', 'identity', 'issuer'])
def test_real_library_rejects_changed_evidence(verifier, mutation, tmp_path):
    raw = json.loads((FIXTURE/'upstream.sigstore.json').read_bytes())
    expected = policy()
    if mutation == 'signature':
        raw['dsseEnvelope']['signatures'][0]['sig'] = base64.b64encode(b'invalid').decode()
    elif mutation == 'payload':
        raw['dsseEnvelope']['payload'] = base64.b64encode(b'{}').decode()
    elif mutation == 'proof':
        raw['verificationMaterial']['tlogEntries'][0]['inclusionProof']['rootHash'] = base64.b64encode(b'0'*32).decode()
    elif mutation == 'identity':
        expected = Identity(identity='https://github.com/SectorAlpha/AlphaGSM/.github/workflows/release.yml@refs/heads/master', issuer=ISSUER)
    else:
        expected = Identity(identity=IDENTITY, issuer='https://untrusted.invalid')
    with pytest.raises((VerificationError, ValueError)):
        verifier.verify_dsse(Bundle.from_json(json.dumps(raw).encode()), expected)


@pytest.mark.timeout(90)
def test_valid_upstream_proof_does_not_authorize_alphagsm_release():
    # Avoid importing core.__init__, so this is also publication CLI coverage.
    spec = importlib.util.spec_from_file_location('release_trust_compat', ROOT/'src/core/release_trust.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    with pytest.raises(module.ReleaseTrustError):
        module.verify_release_manifest(b'{}', (FIXTURE/'upstream.sigstore.json').read_bytes(),
                                       expected_version='1.2.3', expected_target='linux-x86_64')


@pytest.mark.timeout(90)
def test_official_gh_cross_checks_fixture_and_rejects_modified_artifact(tmp_path):
    args = ['gh', 'attestation', 'verify', str(FIXTURE/'upstream.whl'), '--bundle', str(FIXTURE/'upstream.sigstore.json'),
            '--repo', 'malancas/attest-demo', '--signer-workflow', 'github/artifact-attestations-workflows/.github/workflows/attest.yml', '--signer-digest', IDENTITY.split('@')[1], '--cert-oidc-issuer', ISSUER]
    result = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout+result.stderr
    bad = tmp_path/'changed.whl'
    bad.write_bytes(b'changed')
    args[3] = str(bad)
    assert subprocess.run(args, capture_output=True, timeout=60, check=False).returncode != 0
