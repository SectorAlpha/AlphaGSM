"""Authenticate release metadata using the maintained public Sigstore verifier.

This module deliberately has no application imports. Source/git users do not
need Sigstore; frozen builds carry it and fail closed if it is unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

MAX_METADATA_BYTES = 1024 * 1024
MAX_PAYLOAD_BYTES = 512 * 1024**2
TARGETS = frozenset(f'{system}-{arch}' for system in ('linux', 'macos', 'windows')
                    for arch in ('x86_64', 'aarch64'))


class ReleaseTrustError(ValueError):
    """Release authentication or its pinned provenance policy failed."""


@dataclass(frozen=True)
class VerifiedRelease:
    """The selected executable identity, derived only from authenticated metadata."""
    version: str
    revision: str
    target: str
    asset_name: str
    sha256: str


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseTrustError('Duplicate release metadata key.')
        result[key] = value
    return result


def _json(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_METADATA_BYTES:
        raise ReleaseTrustError('Release metadata is missing or oversized.')
    return json.loads(data, object_pairs_hook=_unique_object)


def _policy():
    return _json(Path(__file__).with_name('release_trust_policy.json').read_bytes())


def _refs(version, policy):
    return (policy['branch'], 'refs/tags/v'+version)


def _certificate_policy(version, policy):
    # Import lazily: Python 3.10 git self-update must not load this dependency.
    from sigstore.verify import policy as sigpolicy  # pylint: disable=import-outside-toplevel

    repository = 'https://github.com/'+policy['repository']
    return sigpolicy.AnyOf([
        sigpolicy.AllOf([
            sigpolicy.Identity(identity=repository+'/'+policy['workflow']+'@'+ref,
                               issuer=policy['issuer']),
            sigpolicy.OIDCIssuerV2(policy['issuer']),
            sigpolicy.OIDCBuildSignerURI(repository+'/'+policy['workflow']+'@'+ref),
            sigpolicy.OIDCSourceRepositoryURI(repository),
            sigpolicy.OIDCSourceRepositoryRef(ref),
            sigpolicy.OIDCRunnerEnvironment(policy['runnerEnvironment']),
        ]) for ref in _refs(version, policy)
    ])


def _verify_dsse(bundle_bytes, version):
    from sigstore.errors import VerificationError  # pylint: disable=import-outside-toplevel
    from sigstore.models import Bundle  # pylint: disable=import-outside-toplevel
    from sigstore.verify import Verifier  # pylint: disable=import-outside-toplevel

    bundle = Bundle.from_json(bundle_bytes)
    maintained_verifier = Verifier.production()
    try:
        result = maintained_verifier.verify_dsse(bundle, _certificate_policy(version, _policy()))
    except VerificationError as error:
        raise ReleaseTrustError('Release proof failed trusted identity or signature verification.') from error
    # Bind source revision and ref in the authenticated payload to certificate
    # claims too. No certificate parsing or cryptographic primitives live here.
    statement = _json(result[1])
    definition = statement['predicate']['buildDefinition']
    revision = definition['resolvedDependencies'][0]['digest']['gitCommit']
    ref = definition['externalParameters']['workflow']['ref']
    from sigstore.verify.policy import AllOf, OIDCSourceRepositoryDigest, OIDCSourceRepositoryRef  # pylint: disable=import-outside-toplevel
    AllOf([OIDCSourceRepositoryDigest(revision), OIDCSourceRepositoryRef(ref)]).verify(bundle.signing_certificate)
    return result


def asset_names(version):
    """Return the complete six-target public payload inventory."""
    names = set()
    binaries = {}
    for target in TARGETS:
        system, arch = target.split('-')
        raw = f'alphagsm-{version}-{system}-'+('X64' if arch == 'x86_64' else 'ARM64')
        binary = raw+('.exe' if system == 'windows' else '')
        archive = f'alphagsm-{version}-{target}.zip'
        names.update((binary, binary+'.sha256', raw+'.dependencies.txt', archive, archive+'.sha256'))
        binaries[target] = binary
    return names, binaries


def _subjects(statement):
    subjects = statement['subject']
    if not isinstance(subjects, list) or len(subjects) != 31:
        raise ReleaseTrustError('Authenticated manifest and all 30 payload subjects are required.')
    result = {}
    for row in subjects:
        name = row['name']
        if not isinstance(name, str) or name in result:
            raise ReleaseTrustError('Duplicate or invalid attestation subject.')
        digest = row['digest']['sha256']
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ReleaseTrustError('Invalid attestation digest.')
        result[name] = digest
    return result


def _validate_provenance(statement, policy, version, revision):
    definition = statement['predicate']['buildDefinition']
    workflow = definition['externalParameters']['workflow']
    repository = 'https://github.com/'+policy['repository']
    ref = workflow['ref']
    if any((statement['_type'] != policy['statementType'],
            statement['predicateType'] != policy['predicateType'],
            definition['buildType'] != policy['buildType'], ref not in _refs(version, policy),
            workflow['repository'] != repository, workflow['path'] != policy['workflow'],
            definition['internalParameters']['github']['runner_environment'] != policy['runnerEnvironment'],
            definition['resolvedDependencies'] != [{'uri': 'git+'+repository+'@'+ref, 'digest': {'gitCommit': revision}}],
            statement['predicate']['runDetails']['builder']['id'] != repository+'/'+policy['workflow']+'@'+ref)):
        raise ReleaseTrustError('Release provenance does not match the trusted workflow and source.')


def _validate_signing(signing):
    if set(signing) != TARGETS:
        raise ReleaseTrustError('Native signing disclosures must cover every target.')
    for target, record in signing.items():
        system = target.split('-')[0]
        allowed = {'linux': {('not-applicable', None)},
                   'macos': {('unsigned-disclosed', None), ('developer-id-notarized', 'apple')},
                   'windows': {('unsigned-bootstrap', None), ('authenticode', 'signpath')}}[system]
        if (record['status'], record['provider']) not in allowed:
            raise ReleaseTrustError('Unsupported native signing disclosure.')
        if 'receiptSha256' in record and not re.fullmatch('[0-9a-f]{64}', record['receiptSha256']):
            raise ReleaseTrustError('Invalid native signing receipt digest.')


def verify_release_manifest(manifest_bytes, bundle_bytes, *, expected_version, expected_target, verifier=None):
    """Authenticate the manifest before trusting any identity or payload fields.

    ``verifier`` is an internal unit-test callback taking (bundle_bytes, version)
    and returning verified (media_type, payload_bytes). Production always uses
    the maintained Sigstore Bundle + Verifier.verify_dsse APIs and public roots.
    """
    try:
        if (not isinstance(expected_version, str)
                or not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', expected_version)
                or expected_target not in TARGETS):
            raise ReleaseTrustError('Invalid expected release identity.')
        if not isinstance(bundle_bytes, bytes) or not 0 < len(bundle_bytes) <= MAX_METADATA_BYTES:
            raise ReleaseTrustError('Release attestation is missing or oversized.')
        media_type, payload = (verifier or _verify_dsse)(bundle_bytes, expected_version)
        if media_type != 'application/vnd.in-toto+json':
            raise ReleaseTrustError('Unsupported attestation payload type.')
        statement = _json(payload)
        subjects = _subjects(statement)
        if (not isinstance(manifest_bytes, bytes) or not 0 < len(manifest_bytes) <= MAX_METADATA_BYTES
                or subjects.get('release-manifest.json') != hashlib.sha256(manifest_bytes).hexdigest()):
            raise ReleaseTrustError('Release manifest is not bound to the authenticated attestation.')
        manifest = _json(manifest_bytes)
        revision = manifest['revision']
        if any((not isinstance(manifest['schemaVersion'], int), isinstance(manifest['schemaVersion'], bool),
                manifest['schemaVersion'] != 1, manifest['version'] != expected_version,
                not isinstance(revision, str), not re.fullmatch('[0-9a-f]{40}', revision),
                manifest['targets'] != sorted(TARGETS))):
            raise ReleaseTrustError('Authenticated release manifest identity is invalid.')
        _validate_provenance(statement, _policy(), expected_version, revision)
        _validate_signing(manifest['nativeSigning'])
        names, binaries = asset_names(expected_version)
        rows = manifest['files']
        if not isinstance(rows, list) or len(rows) != len(names):
            raise ReleaseTrustError('Incomplete authenticated release inventory.')
        files = {}
        for row in rows:
            name, digest, size = row['name'], row['sha256'], row['size']
            if any((name not in names, name in files, not isinstance(digest, str),
                    not re.fullmatch('[0-9a-f]{64}', digest), not isinstance(size, int), isinstance(size, bool),
                    not 0 < size <= MAX_PAYLOAD_BYTES, subjects.get(name) != digest)):
                raise ReleaseTrustError('Invalid authenticated release file inventory or digest.')
            files[name] = digest
        if set(subjects) != names | {'release-manifest.json'}:
            raise ReleaseTrustError('Attestation subjects differ from the complete release inventory.')
        name = binaries[expected_target]
        return VerifiedRelease(expected_version, revision, expected_target, name, files[name])
    except ReleaseTrustError:
        raise
    except ImportError as error:
        raise ReleaseTrustError('Maintained release verifier is unavailable; no executable was replaced.') from error
    except Exception as error:  # Dependency, network, JSON and verification failures all fail closed.
        raise ReleaseTrustError('Release authentication failed; no executable was replaced.') from error


def run_verification(args, *, stdout=None, stderr=None):
    """Read bounded proof files without application configuration or replacement.

    Four positional arguments are accepted: manifest, bundle, release version,
    and native target. There are no alternate roots, policies or trust settings.
    """
    import sys
    from dataclasses import asdict
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if len(args) != 4:
        print('Invalid release-proof verification invocation.', file=stderr)
        return 2
    manifest_path, bundle_path, version, target = args
    try:
        contents = []
        for name in (manifest_path, bundle_path):
            path = Path(name)
            if path.is_symlink() or not path.is_file():
                raise ReleaseTrustError('Release proof must be a regular file.')
            with path.open('rb') as handle:
                data = handle.read(MAX_METADATA_BYTES+1)
            if not 0 < len(data) <= MAX_METADATA_BYTES:
                raise ReleaseTrustError('Release proof is missing or oversized.')
            contents.append(data)
        verified = verify_release_manifest(contents[0], contents[1], expected_version=version, expected_target=target)
    except (ReleaseTrustError, OSError) as error:
        print(error, file=stderr)
        return 1
    print(json.dumps(asdict(verified), sort_keys=True), file=stdout)
    return 0


def main():
    """Verify publication evidence without importing application configuration."""
    import argparse  # pylint: disable=import-outside-toplevel
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--target', required=True, choices=sorted(TARGETS))
    parser.add_argument('--revision')
    args = parser.parse_args()
    verified = verify_release_manifest(args.manifest.read_bytes(), args.bundle.read_bytes(),
                                       expected_version=args.version, expected_target=args.target)
    if args.revision is not None and verified.revision != args.revision:
        raise ReleaseTrustError('Release revision does not match the trusted publication source.')
    print('Authenticated release '+verified.version+' from '+verified.revision)


if __name__ == '__main__':
    main()
