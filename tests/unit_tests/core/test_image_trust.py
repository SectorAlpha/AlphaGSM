"""Runtime image verification: OCI referrer discovery and provenance policy, with injected network and verifier."""
import hashlib
import json

import pytest

from core import image_trust
from core.image_trust import ImageTrustError

REPOSITORY = 'sectoralpha/alphagsm-java-runtime'
SUBJECT = 'ghcr.io/' + REPOSITORY
SOURCE = 'https://github.com/SectorAlpha/AlphaGSM'
WORKFLOW = '.github/workflows/build-runtime-family-images.yml'
REF = 'refs/heads/master'
COMMIT = 'a' * 40
BUNDLE_TYPE = 'application/vnd.dev.sigstore.bundle.v0.3+json'
INDEX_TYPE = 'application/vnd.oci.image.index.v1+json'
MANIFEST_TYPE = 'application/vnd.oci.image.manifest.v1+json'


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def statement(image_digest, **changes):
    value = {
        '_type': 'https://in-toto.io/Statement/v1',
        'subject': [{'name': SUBJECT, 'digest': {'sha256': image_digest.split(':', 1)[1]}}],
        'predicateType': 'https://slsa.dev/provenance/v1',
        'predicate': {
            'buildDefinition': {
                'buildType': 'https://actions.github.io/buildtypes/workflow/v1',
                'externalParameters': {'workflow': {'ref': REF, 'repository': SOURCE, 'path': WORKFLOW}},
                'internalParameters': {'github': {'runner_environment': 'github-hosted'}},
                'resolvedDependencies': [{'uri': 'git+' + SOURCE + '@' + REF, 'digest': {'gitCommit': COMMIT}}],
            },
            'runDetails': {'builder': {'id': SOURCE + '/' + WORKFLOW + '@' + REF},
                           'metadata': {'invocationId': SOURCE + '/actions/runs/1/attempts/1'}},
        },
    }
    for path, replacement in changes.items():
        target = value
        keys = path.split('.')
        for key in keys[:-1]:
            target = target[int(key)] if key.isdigit() else target[key]
        target[keys[-1]] = replacement
    return value


class Registry:
    """Serves the exact bytes a GHCR repository returns, keyed by request path."""

    def __init__(self, tag='latest'):
        self.image = json.dumps({'schemaVersion': 2, 'mediaType': INDEX_TYPE, 'manifests': []}).encode()
        self.image_digest = digest(self.image)
        self.bundle = json.dumps({'mediaType': BUNDLE_TYPE, 'statement': 'opaque'}).encode()
        self.bundle_manifest = self.manifest_for(self.bundle, self.image_digest)
        self.referrers = json.dumps({'schemaVersion': 2, 'mediaType': INDEX_TYPE, 'manifests': [
            {'mediaType': MANIFEST_TYPE, 'digest': digest(self.bundle_manifest), 'size': len(self.bundle_manifest),
             'artifactType': BUNDLE_TYPE,
             'annotations': {'dev.sigstore.bundle.predicateType': 'https://slsa.dev/provenance/v1'}}]}).encode()
        self.paths = {}
        self.publish(tag)
        self.requests = []

    def manifest_for(self, bundle, subject_digest, artifact_type=BUNDLE_TYPE):
        return json.dumps({'schemaVersion': 2, 'mediaType': MANIFEST_TYPE, 'artifactType': artifact_type,
                           'config': {'mediaType': 'application/vnd.oci.empty.v1+json', 'digest': digest(b'{}'), 'size': 2},
                           'layers': [{'mediaType': BUNDLE_TYPE, 'digest': digest(bundle), 'size': len(bundle)}],
                           'subject': {'mediaType': INDEX_TYPE, 'digest': subject_digest, 'size': 1}}).encode()

    def publish(self, tag):
        base = '/v2/' + REPOSITORY
        self.paths.update({
            base + '/manifests/' + tag: (INDEX_TYPE, self.image),
            base + '/manifests/' + self.image_digest: (INDEX_TYPE, self.image),
            base + '/manifests/' + self.image_digest.replace(':', '-'): (INDEX_TYPE, self.referrers),
            base + '/manifests/' + digest(self.bundle_manifest): (MANIFEST_TYPE, self.bundle_manifest),
            base + '/blobs/' + digest(self.bundle): (BUNDLE_TYPE, self.bundle),
        })

    def fetch(self, path, accept, token):
        self.requests.append((path, token))
        if path not in self.paths:
            raise ImageTrustError('missing ' + path)
        return self.paths[path][1]

    def token(self, repository):
        assert repository == REPOSITORY
        return 'anonymous-pull-token'


def verifier_returning(value):
    calls = []

    def verify(bundle_bytes, policy):
        calls.append((bundle_bytes, policy))
        return 'application/vnd.in-toto+json', json.dumps(value).encode()
    verify.calls = calls
    return verify


def run(registry, reference=SUBJECT + ':latest', value=None):
    value = statement(registry.image_digest) if value is None else value
    return image_trust.verify_image(reference, fetch=registry.fetch, token=registry.token, verifier=verifier_returning(value))


def test_tag_is_resolved_to_the_digest_of_the_bytes_and_provenance_is_bound_to_it():
    registry = Registry()
    result = run(registry)
    assert result.digest == registry.image_digest
    assert result.pinned == SUBJECT + '@' + registry.image_digest
    assert result.source_commit == COMMIT
    assert result.workflow_run == SOURCE + '/actions/runs/1/attempts/1'
    assert all(token == 'anonymous-pull-token' for _, token in registry.requests)


def test_digest_reference_must_match_the_served_bytes():
    registry = Registry()
    registry.paths['/v2/' + REPOSITORY + '/manifests/' + registry.image_digest] = (INDEX_TYPE, b'{"tampered":true}')
    with pytest.raises(ImageTrustError, match='digest'):
        run(registry, SUBJECT + '@' + registry.image_digest)


@pytest.mark.parametrize('reference', [
    'ghcr.io/someone-else/alphagsm-java-runtime:latest',
    'docker.io/sectoralpha/alphagsm-java-runtime:latest',
    'ghcr.io/sectoralpha/alphagsm-unknown-runtime:latest',
    'ghcr.io/sectoralpha/alphagsm-java-runtime:../../x',
    'ghcr.io/sectoralpha/alphagsm-java-runtime@sha256:' + 'z' * 64,
    'ghcr.io/sectoralpha/alphagsm-java-runtime',
])
def test_only_published_alphagsm_runtime_images_are_accepted(reference):
    with pytest.raises(ImageTrustError):
        image_trust.parse_reference(reference)


def test_tampered_bundle_blob_is_rejected_before_signature_verification():
    registry = Registry()
    path = '/v2/' + REPOSITORY + '/blobs/' + digest(registry.bundle)
    registry.paths[path] = (BUNDLE_TYPE, registry.bundle + b' ')
    verify = verifier_returning(statement(registry.image_digest))
    with pytest.raises(ImageTrustError, match='No verified'):
        image_trust.verify_image(SUBJECT + ':latest', fetch=registry.fetch, token=registry.token, verifier=verify)
    assert verify.calls == []


def test_bundle_attached_to_a_different_image_is_ignored():
    registry = Registry()
    registry.bundle_manifest = registry.manifest_for(registry.bundle, digest(b'other image'))
    entry = json.loads(registry.referrers)
    entry['manifests'][0].update(digest=digest(registry.bundle_manifest), size=len(registry.bundle_manifest))
    registry.referrers = json.dumps(entry).encode()
    registry.publish('latest')
    with pytest.raises(ImageTrustError, match='No verified'):
        run(registry)


def test_missing_referrers_means_unverified():
    registry = Registry()
    del registry.paths['/v2/' + REPOSITORY + '/manifests/' + registry.image_digest.replace(':', '-')]
    with pytest.raises(ImageTrustError, match='No verified'):
        run(registry)


@pytest.mark.parametrize('changes', [
    {'subject.0.digest': {'sha256': 'b' * 64}},
    {'subject.0.name': 'ghcr.io/sectoralpha/alphagsm-docker-runtime'},
    {'predicateType': 'https://slsa.dev/provenance/v0.2'},
    {'_type': 'https://in-toto.io/Statement/v0.1'},
    {'predicate.buildDefinition.buildType': 'https://example.invalid/build'},
    {'predicate.buildDefinition.externalParameters.workflow.path': '.github/workflows/release.yml'},
    {'predicate.buildDefinition.externalParameters.workflow.ref': 'refs/heads/feature'},
    {'predicate.buildDefinition.externalParameters.workflow.repository': 'https://github.com/fork/AlphaGSM'},
    {'predicate.buildDefinition.internalParameters.github.runner_environment': 'self-hosted'},
    {'predicate.runDetails.builder.id': 'https://github.com/fork/AlphaGSM/x@refs/heads/master'},
])
def test_provenance_must_name_this_image_and_the_trusted_runtime_workflow(changes):
    registry = Registry()
    with pytest.raises(ImageTrustError):
        run(registry, value=statement(registry.image_digest, **changes))


def test_signature_failure_from_the_maintained_verifier_is_reported_as_untrusted():
    registry = Registry()

    def failing(bundle_bytes, policy):
        raise image_trust.SignatureFailure('bad signature')
    with pytest.raises(ImageTrustError, match='No verified'):
        image_trust.verify_image(SUBJECT + ':latest', fetch=registry.fetch, token=registry.token, verifier=failing)


def test_responses_are_size_bounded():
    registry = Registry()
    registry.paths['/v2/' + REPOSITORY + '/manifests/latest'] = (INDEX_TYPE, b' ' * (image_trust.MAX_MANIFEST_BYTES + 1))
    with pytest.raises(ImageTrustError):
        run(registry)


def test_cli_prints_the_pinned_reference_and_exits_nonzero_when_unverified(monkeypatch, capsys):
    registry = Registry()
    verified = run(registry)
    monkeypatch.setattr(image_trust, 'verify_image', lambda reference: verified)
    assert image_trust.main([SUBJECT + ':latest']) == 0
    out = capsys.readouterr().out
    assert 'docker pull ' + SUBJECT + '@' + registry.image_digest in out
    def refuse(reference):
        raise ImageTrustError('No verified provenance for this image.')
    monkeypatch.setattr(image_trust, 'verify_image', refuse)
    assert image_trust.main([SUBJECT + ':latest']) == 1
    assert 'NOT VERIFIED' in capsys.readouterr().err


def test_policy_pins_the_runtime_image_workflow_identity():
    policy = image_trust.load_policy()
    assert policy['repository'] == 'SectorAlpha/AlphaGSM'
    assert policy['workflow'] == WORKFLOW
    assert policy['branch'] == REF
    assert policy['issuer'] == 'https://token.actions.githubusercontent.com'
    assert set(policy['families']) == {'java', 'quake-linux', 'service-console', 'simple-tcp', 'steamcmd-linux',
                                       'wine-proton', 'docker'}
