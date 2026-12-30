"""Policy tests; injected DSSE callback does not establish signature validity."""
import copy
import hashlib
import importlib
import importlib.util
import json

import pytest


def trust():
    assert importlib.util.find_spec('core.release_trust') is not None, 'Authenticated release verification is missing'
    return importlib.import_module('core.release_trust')


def encode(value):
    return json.dumps(value, separators=(',', ':')).encode()


@pytest.fixture
def release():
    version, revision = '1.2.3', 'a' * 40
    targets = sorted(f'{s}-{a}' for s in ('linux', 'macos', 'windows') for a in ('x86_64', 'aarch64'))
    files, signing = [], {}
    for target in targets:
        system, arch = target.split('-')
        raw = f'alphagsm-{version}-{system}-' + ('X64' if arch == 'x86_64' else 'ARM64')
        binary = raw + ('.exe' if system == 'windows' else '')
        archive = f'alphagsm-{version}-{target}.zip'
        for name in (binary, binary+'.sha256', raw+'.dependencies.txt', archive, archive+'.sha256'):
            files.append({'name': name, 'size': 3, 'sha256': hashlib.sha256(b'new').hexdigest()})
        signing[target] = {'status': {'linux':'not-applicable','macos':'unsigned-disclosed','windows':'unsigned-bootstrap'}[system], 'provider': None}
    manifest = {'schemaVersion': 1, 'version': version, 'revision': revision, 'targets': targets,
                'files': files, 'nativeSigning': signing}
    ref = 'refs/tags/v'+version
    statement = {'_type': 'https://in-toto.io/Statement/v1',
                 'predicateType': 'https://slsa.dev/provenance/v1',
                 'subject': [], 'predicate': {
                     'buildDefinition': {'buildType': 'https://actions.github.io/buildtypes/workflow/v1',
                                         'externalParameters': {'workflow': {'repository': 'https://github.com/SectorAlpha/AlphaGSM',
                                                                            'path': '.github/workflows/release.yml', 'ref': ref}},
                                         'internalParameters': {'github': {'runner_environment': 'github-hosted'}},
                                         'resolvedDependencies': [{'uri': 'git+https://github.com/SectorAlpha/AlphaGSM@'+ref,
                                                                   'digest': {'gitCommit': revision}}]},
                     'runDetails': {'builder': {'id': 'https://github.com/SectorAlpha/AlphaGSM/.github/workflows/release.yml@'+ref}}}}
    return manifest, statement


def verify(manifest, statement, *, bind=True):
    data = encode(manifest)
    if bind:
        statement = copy.deepcopy(statement)
        statement['subject'] = [{'name': 'release-manifest.json', 'digest': {'sha256': hashlib.sha256(data).hexdigest()}},
                                *({'name': row['name'], 'digest': {'sha256': row['sha256']}} for row in manifest['files'])]
    return trust().verify_release_manifest(data, b'unit-proof', expected_version='1.2.3', expected_target='linux-x86_64',
                                           verifier=lambda *_: ('application/vnd.in-toto+json', encode(statement)))


def test_verified_manifest_selects_exact_case_sensitive_raw_payload(release):
    result = verify(*release)
    assert (result.version, result.revision, result.target, result.asset_name, result.sha256) == (
        '1.2.3', 'a'*40, 'linux-x86_64', 'alphagsm-1.2.3-linux-X64', hashlib.sha256(b'new').hexdigest())


@pytest.mark.parametrize('field,value', [('version','2.0.0'), ('revision','evil'), ('schemaVersion',2), ('targets',['linux-x86_64'])])
def test_rejects_invalid_authenticated_manifest_identity(release, field, value):
    manifest, statement = release
    manifest[field] = value
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement)


def test_rejects_manifest_not_bound_to_signed_subject(release):
    manifest, statement = release
    statement['subject'] = [{'name': 'release-manifest.json', 'digest': {'sha256': '0'*64}}]
    with pytest.raises(trust().ReleaseTrustError, match='manifest'):
        verify(manifest, statement, bind=False)


@pytest.mark.parametrize('field,value', [('repository','https://github.com/attacker/AlphaGSM'), ('path','.github/workflows/binary.yml'),
                                        ('ref','refs/heads/feature'), ('ref','refs/tags/v2.0.0')])
def test_rejects_wrong_provenance_workflow(release, field, value):
    manifest, statement = release
    statement['predicate']['buildDefinition']['externalParameters']['workflow'][field] = value
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement)


def test_rejects_self_hosted_provenance(release):
    manifest, statement = release
    statement['predicate']['buildDefinition']['internalParameters']['github']['runner_environment'] = 'self-hosted'
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement)


def test_rejects_provenance_revision_mismatch(release):
    manifest, statement = release
    statement['predicate']['buildDefinition']['resolvedDependencies'][0]['digest']['gitCommit'] = 'b'*40
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement)


@pytest.mark.parametrize('mutation', ['duplicate','unsafe','missing','digest'])
def test_rejects_ambiguous_or_incomplete_file_inventory(release, mutation):
    manifest, statement = release
    if mutation == 'duplicate':
        manifest['files'].append(manifest['files'][0])
    elif mutation == 'unsafe':
        manifest['files'][0]['name'] = '../alphagsm'
    elif mutation == 'missing':
        manifest['files'].pop()
    else:
        manifest['files'][0]['sha256'] = 'invalid'
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement)


def test_signature_verifier_failure_is_closed(release):
    module = trust()
    def rejected(*_):
        raise ValueError('invalid signature')
    with pytest.raises(module.ReleaseTrustError):
        module.verify_release_manifest(encode(release[0]), b'bad', expected_version='1.2.3',
                                       expected_target='linux-x86_64', verifier=rejected)


def test_rejects_non_dsse_bundle_before_interpreting_manifest():
    module = trust()
    with pytest.raises(module.ReleaseTrustError):
        module.verify_release_manifest(b'{}', b'{}', expected_version='1.2.3', expected_target='linux-x86_64')


@pytest.mark.parametrize('media', ['text/plain', 'application/json'])
def test_rejects_non_intoto_signed_payload(release, media):
    module = trust()
    with pytest.raises(module.ReleaseTrustError):
        module.verify_release_manifest(encode(release[0]), b'proof', expected_version='1.2.3', expected_target='linux-x86_64',
                                       verifier=lambda *_: (media, encode(release[1])))


def test_untrusted_manifest_fields_are_never_parsed_before_authentication():
    module = trust()
    with pytest.raises(module.ReleaseTrustError, match='authentication'):
        module.verify_release_manifest(b'not json', b'proof', expected_version='1.2.3', expected_target='linux-x86_64',
                                       verifier=lambda *_: (_ for _ in ()).throw(ValueError('bad proof')))


def test_rejects_duplicate_subject_names(release):
    manifest, statement = release
    data = encode(manifest)
    subject = {'name': 'release-manifest.json', 'digest': {'sha256': hashlib.sha256(data).hexdigest()}}
    statement['subject'] = [subject] * 31
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement, bind=False)


def test_missing_verifier_has_explicit_fail_closed_diagnostic(release):
    module = trust()
    def unavailable(*_):
        raise ModuleNotFoundError('sigstore is unavailable')
    with pytest.raises(module.ReleaseTrustError, match='unavailable'):
        module.verify_release_manifest(encode(release[0]), b'proof', expected_version='1.2.3',
                                       expected_target='linux-x86_64', verifier=unavailable)


def test_read_only_verification_mode_returns_authenticated_identity(monkeypatch, tmp_path, capsys):
    module = trust()
    assert hasattr(module, 'run_verification'), 'Read-only release proof mode is missing'
    manifest, bundle = tmp_path/'manifest.json', tmp_path/'bundle.json'
    manifest.write_bytes(b'manifest')
    bundle.write_bytes(b'bundle')
    calls = []
    def verified(first, second, **kwargs):
        calls.append((first, second, kwargs))
        return module.VerifiedRelease('1.2.3', 'a'*40, 'linux-x86_64', 'alphagsm', 'b'*64)
    monkeypatch.setattr(module, 'verify_release_manifest', verified)
    assert module.run_verification([str(manifest), str(bundle), '1.2.3', 'linux-x86_64']) == 0
    assert calls == [(b'manifest', b'bundle', {'expected_version':'1.2.3', 'expected_target':'linux-x86_64'})]
    assert json.loads(capsys.readouterr().out)['revision'] == 'a'*40
    assert manifest.read_bytes() == b'manifest' and bundle.read_bytes() == b'bundle'
    assert sorted(file.name for file in tmp_path.iterdir()) == ['bundle.json', 'manifest.json']


@pytest.mark.parametrize('args', [[], ['one'], ['one', 'two', 'version', 'target', '--trust-root']])
def test_read_only_verification_mode_has_no_trust_override_arguments(args, capsys):
    module = trust()
    assert hasattr(module, 'run_verification'), 'Read-only release proof mode is missing'
    assert module.run_verification(args) == 2
    assert 'Invalid' in capsys.readouterr().err


def test_read_only_verification_rejects_oversized_metadata(monkeypatch, tmp_path):
    module = trust()
    assert hasattr(module, 'run_verification'), 'Read-only release proof mode is missing'
    manifest, bundle = tmp_path/'manifest', tmp_path/'bundle'
    manifest.write_bytes(b'x'*(module.MAX_METADATA_BYTES+1))
    bundle.write_bytes(b'{}')
    monkeypatch.setattr(module, 'verify_release_manifest', lambda *_args, **_kwargs: pytest.fail('oversized proof reached verifier'))
    assert module.run_verification([str(manifest), str(bundle), '1.2.3', 'linux-x86_64']) == 1


def test_authenticated_apple_notarization_disclosure_is_forward_compatible(release):
    manifest, statement = release
    for target in ('macos-x86_64','macos-aarch64'):
        manifest['nativeSigning'][target] = {'status':'developer-id-notarized','provider':'apple'}
    assert verify(manifest, statement).version == '1.2.3'


@pytest.mark.parametrize('status,provider', [('developer-id-notarized',None),('unsigned-disclosed','apple'),
                                            ('developer-id-notarized','signpath'),('notarized','apple'),
                                            ('developer-id-notarized','unknown')])
def test_apple_disclosure_rejects_unrecognized_or_mismatched_pairs(release, status, provider):
    manifest, statement = release
    manifest['nativeSigning']['macos-aarch64'] = {'status':status,'provider':provider}
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement)


def test_apple_disclosure_never_authorizes_unbound_manifest(release):
    manifest, statement = release
    manifest['nativeSigning']['macos-aarch64'] = {'status':'developer-id-notarized','provider':'apple'}
    statement['subject'] = [{'name':'release-manifest.json','digest':{'sha256':'0'*64}}]
    with pytest.raises(trust().ReleaseTrustError):
        verify(manifest, statement, bind=False)
