"""Verify a published AlphaGSM runtime image without registry credentials.

Testers and operators can check that an image on GitHub Container Registry was
built from AlphaGSM's default branch by the runtime-image workflow before they
run it. Nothing here needs a GitHub account: GHCR issues anonymous pull tokens
for public images, and the build provenance is stored beside the image as an
OCI referrer (GHCR uses the OCI 1.1 ``sha256-<digest>`` tag fallback, not the
referrers API).

The cryptography is entirely the maintained Sigstore library
(``Verifier.production().verify_dsse``) with Sigstore's public trust roots.
This module only discovers the evidence, checks digests of every byte it
fetched, and applies AlphaGSM's identity and provenance policy.

Run it with the pinned release verifier installed::

    python -m pip install --require-hashes --only-binary=:all: -r requirements-release-trust.lock
    python src/core/image_trust.py ghcr.io/sectoralpha/alphagsm-java-runtime:latest
"""

import argparse
import dataclasses
import hashlib
import json
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024
MAX_BUNDLES = 16
TIMEOUT_SECONDS = 30
BUNDLE_TYPE = 'application/vnd.dev.sigstore.bundle.v0.3+json'
MANIFEST_ACCEPT = ', '.join((
    'application/vnd.oci.image.index.v1+json', 'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.docker.distribution.manifest.v2+json'))
_DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
_TAG = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z')


class ImageTrustError(ValueError):
    """The image could not be verified; the message is safe to show."""


class SignatureFailure(Exception):
    """The maintained Sigstore verifier rejected a bundle."""


@dataclasses.dataclass(frozen=True)
class VerifiedImage:
    """An image digest whose provenance passed the AlphaGSM policy."""
    subject: str
    digest: str
    source_commit: str
    workflow_run: str

    @property
    def pinned(self):
        """The reference to pull: by digest, so a moved tag cannot swap the image."""
        return self.subject + '@' + self.digest


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ImageTrustError('Duplicate JSON field in registry or provenance data.')
        result[key] = value
    return result


def _json(data):
    try:
        return json.loads(data, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeDecodeError) as error:
        raise ImageTrustError('Registry or provenance data is not valid JSON.') from error


def load_policy():
    """Return the fixed trust policy shipped with AlphaGSM."""
    return _json(Path(__file__).with_name('image_trust_policy.json').read_bytes())


def parse_reference(reference, policy=None):
    """Split an AlphaGSM runtime image reference into (repository, tag or digest)."""
    policy = policy or load_policy()
    if not isinstance(reference, str):
        raise ImageTrustError('An image reference is required.')
    prefix = policy['registry'] + '/' + policy['namespace'] + '/'
    if not reference.startswith(prefix):
        raise ImageTrustError('Only ' + prefix + 'alphagsm-<family>-runtime images can be verified.')
    rest = reference[len(prefix):]
    if '@' in rest:
        name, version = rest.split('@', 1)
        if not _DIGEST.fullmatch(version):
            raise ImageTrustError('An image digest must be sha256:<64 lowercase hex>.')
    elif ':' in rest:
        name, version = rest.split(':', 1)
        if not _TAG.fullmatch(version):
            raise ImageTrustError('The image tag is not valid.')
    else:
        raise ImageTrustError('Give a tag or digest, for example :latest.')
    families = {policy['imageName'].format(family=family) for family in policy['families']}
    if name not in families:
        raise ImageTrustError('Unknown AlphaGSM runtime image family.')
    return policy['namespace'] + '/' + name, version


class _NoCredentialRedirect(urllib.request.HTTPRedirectHandler):
    """Follow GHCR's blob redirects without sending the pull token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            redirected.remove_header('Authorization')
        if redirected is not None and urllib.parse.urlsplit(newurl).scheme != 'https':
            raise ImageTrustError('The registry redirected to an insecure address.')
        return redirected


def _read(url, headers, limit):
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_NoCredentialRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            data = response.read(limit + 1)
    except OSError as error:  # ImageTrustError (an insecure redirect) is a ValueError and propagates as is.
        raise ImageTrustError('The registry could not be reached or did not have this item.') from error
    if len(data) > limit:
        raise ImageTrustError('A registry response was larger than allowed.')
    return data


def anonymous_token(repository, policy=None):
    """Ask GHCR for an anonymous pull token for a public repository."""
    policy = policy or load_policy()
    query = urllib.parse.urlencode({'scope': 'repository:' + repository + ':pull'})
    data = _read('https://' + policy['registry'] + '/token?' + query, {}, 64 * 1024)
    token = _json(data).get('token')
    if not isinstance(token, str) or not token:
        raise ImageTrustError('The registry did not issue an anonymous pull token.')
    return token


def registry_fetch(path, accept, token, policy=None):
    """GET a registry path with an anonymous bearer token."""
    policy = policy or load_policy()
    limit = MAX_BUNDLE_BYTES if '/blobs/' in path else MAX_MANIFEST_BYTES
    return _read('https://' + policy['registry'] + path, {'Authorization': 'Bearer ' + token, 'Accept': accept}, limit)


def _digest_of(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def _fetch_exact(fetch, path, accept, token, expected, limit):
    data = fetch(path, accept, token)
    if len(data) > limit:
        raise ImageTrustError('A registry response was larger than allowed.')
    if expected is not None and _digest_of(data) != expected:
        raise ImageTrustError('Registry content did not match its digest.')
    return data


def _certificate_policy(policy):
    from sigstore.verify import policy as sigpolicy  # pylint: disable=import-outside-toplevel
    repository = 'https://github.com/' + policy['repository']
    signer = repository + '/' + policy['workflow'] + '@' + policy['branch']
    return sigpolicy.AllOf([
        sigpolicy.Identity(identity=signer, issuer=policy['issuer']),
        sigpolicy.OIDCIssuerV2(policy['issuer']),
        sigpolicy.OIDCBuildSignerURI(signer),
        sigpolicy.OIDCSourceRepositoryURI(repository),
        sigpolicy.OIDCSourceRepositoryRef(policy['branch']),
        sigpolicy.OIDCRunnerEnvironment(policy['runnerEnvironment']),
    ])


def sigstore_verify(bundle_bytes, policy):
    """Verify a DSSE bundle with the maintained Sigstore verifier and public roots."""
    # pylint: disable=import-outside-toplevel
    from sigstore.errors import Error as SigstoreError
    from sigstore.models import Bundle
    from sigstore.verify import Verifier
    from sigstore.verify.policy import OIDCSourceRepositoryDigest
    try:
        bundle = Bundle.from_json(bundle_bytes)
        media_type, payload = Verifier.production().verify_dsse(bundle, _certificate_policy(policy))
        # Bind the commit claimed in the signed statement to the signing certificate too.
        statement = _json(payload)
        commit = statement['predicate']['buildDefinition']['resolvedDependencies'][0]['digest']['gitCommit']
        OIDCSourceRepositoryDigest(commit).verify(bundle.signing_certificate)
    except (SigstoreError, ValueError, KeyError, IndexError, TypeError) as error:
        raise SignatureFailure(str(error)) from error
    return media_type, payload


def _check_statement(statement, policy, subject, image_digest):
    repository = 'https://github.com/' + policy['repository']
    try:
        definition = statement['predicate']['buildDefinition']
        workflow = definition['externalParameters']['workflow']
        ref = workflow['ref']
        dependencies = definition['resolvedDependencies']
        commit = dependencies[0]['digest']['gitCommit']
        checks = (
            statement['_type'] == policy['statementType'],
            statement['predicateType'] == policy['predicateType'],
            definition['buildType'] == policy['buildType'],
            ref == policy['branch'], workflow['repository'] == repository, workflow['path'] == policy['workflow'],
            definition['internalParameters']['github']['runner_environment'] == policy['runnerEnvironment'],
            isinstance(commit, str) and re.fullmatch('[0-9a-f]{40}', commit) is not None,
            dependencies == [{'uri': 'git+' + repository + '@' + ref, 'digest': {'gitCommit': commit}}],
            statement['predicate']['runDetails']['builder']['id'] == repository + '/' + policy['workflow'] + '@' + ref,
            {'name': subject, 'digest': {'sha256': image_digest.split(':', 1)[1]}} in statement['subject'],
        )
    except (KeyError, IndexError, TypeError) as error:
        raise ImageTrustError('Provenance is incomplete.') from error
    if not all(checks):
        raise ImageTrustError('Provenance does not match this image and the trusted AlphaGSM runtime workflow.')
    run = statement['predicate']['runDetails'].get('metadata', {}).get('invocationId', '')
    return commit, run if isinstance(run, str) else ''


def _bundle_candidates(fetch, repository, image_digest, token):
    """Yield bundle bytes attached to the image digest, each checked against the digests that name it."""
    base = '/v2/' + repository
    try:
        listing = _json(_fetch_exact(fetch, base + '/manifests/' + image_digest.replace(':', '-'),
                                     'application/vnd.oci.image.index.v1+json', token, None, MAX_MANIFEST_BYTES))
    except ImageTrustError:
        return
    manifests = listing.get('manifests') if isinstance(listing, dict) else None
    if not isinstance(manifests, list):
        return
    for entry in manifests[:MAX_BUNDLES]:
        if not isinstance(entry, dict) or entry.get('artifactType') != BUNDLE_TYPE:
            continue
        annotations = entry.get('annotations') or {}
        if annotations.get('dev.sigstore.bundle.predicateType') not in (None, 'https://slsa.dev/provenance/v1'):
            continue
        manifest_digest = entry.get('digest')
        if not isinstance(manifest_digest, str) or not _DIGEST.fullmatch(manifest_digest):
            continue
        try:
            manifest = _json(_fetch_exact(fetch, base + '/manifests/' + manifest_digest,
                                          'application/vnd.oci.image.manifest.v1+json', token, manifest_digest,
                                          MAX_MANIFEST_BYTES))
            if (manifest.get('subject') or {}).get('digest') != image_digest:
                continue
            layers = manifest.get('layers')
            if not isinstance(layers, list) or len(layers) != 1 or layers[0].get('mediaType') != BUNDLE_TYPE:
                continue
            blob_digest = layers[0].get('digest')
            if not isinstance(blob_digest, str) or not _DIGEST.fullmatch(blob_digest):
                continue
            yield _fetch_exact(fetch, base + '/blobs/' + blob_digest, BUNDLE_TYPE, token, blob_digest, MAX_BUNDLE_BYTES)
        except ImageTrustError:
            continue


def verify_image(reference, *, fetch=None, token=None, verifier=None, policy=None):
    """Return a VerifiedImage, or raise ImageTrustError if no attached provenance passes the policy.

    ``fetch``, ``token`` and ``verifier`` are injection points for tests; production
    uses anonymous GHCR access and the maintained Sigstore verifier.
    """
    policy = policy or load_policy()
    repository, version = parse_reference(reference, policy)
    fetch = fetch or (lambda path, accept, pull_token: registry_fetch(path, accept, pull_token, policy))
    pull_token = (token or (lambda name: anonymous_token(name, policy)))(repository)
    verifier = verifier or sigstore_verify
    expected = version if version.startswith('sha256:') else None
    image = _fetch_exact(fetch, '/v2/' + repository + '/manifests/' + version, MANIFEST_ACCEPT, pull_token,
                         expected, MAX_MANIFEST_BYTES)
    image_digest = _digest_of(image)
    subject = policy['registry'] + '/' + repository
    last_error = None
    for bundle in _bundle_candidates(fetch, repository, image_digest, pull_token):
        try:
            media_type, payload = verifier(bundle, policy)
            if media_type != 'application/vnd.in-toto+json':
                raise ImageTrustError('Provenance is not an in-toto statement.')
            commit, run = _check_statement(_json(payload), policy, subject, image_digest)
        except (SignatureFailure, ImageTrustError) as error:
            last_error = error
            continue
        return VerifiedImage(subject=subject, digest=image_digest, source_commit=commit, workflow_run=run)
    raise ImageTrustError('No verified AlphaGSM provenance is attached to ' + subject + '@' + image_digest
                          + '. Do not run this image.') from last_error


def main(argv=None):
    """Command-line entry point; exits 0 only for a verified image."""
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('reference', help='for example ghcr.io/sectoralpha/alphagsm-java-runtime:latest')
    args = parser.parse_args(argv)
    try:
        result = verify_image(args.reference)
    except ImageTrustError as error:
        print('NOT VERIFIED: ' + str(error), file=sys.stderr)
        return 1
    print('Verified ' + result.pinned)
    print('Built from ' + load_policy()['repository'] + ' commit ' + result.source_commit)
    if result.workflow_run:
        print('Build run: ' + result.workflow_run)
    print('Use the digest, not the tag, so the image cannot change after this check:')
    print('  docker pull ' + result.pinned)
    return 0


if __name__ == '__main__':
    sys.exit(main())
