"""QA boundary contracts executed only by GitHub Actions."""
import io
import json
from pathlib import Path
import pytest
from jsonschema import Draft202012Validator


def manifest():
    return dict(schemaVersion=1, provider='container', runId='qa-test', game='minecraft.vanilla',
                limits=dict(cpu=2, memoryMiB=1024, diskMiB=256, processes=64,
                            leaseSeconds=120, logBytes=65536), network='none',
                image=dict(reference='sha256:'+'a'*64, proof='local-build'),
                mandatory=['cpu','memory','disk','lease','mounts','network'])


def test_manifest_strict_bounds_and_unknown_fields():
    from core.qa.manifest import validate_manifest
    assert validate_manifest(manifest())['provider'] == 'container'
    for key, value in [('schemaVersion',2),('provider','shell'),('extra',True)]:
        item = manifest(); item[key] = value
        with pytest.raises(ValueError):
            validate_manifest(item)
    item = manifest(); item['limits']['cpu'] = True
    with pytest.raises(ValueError):
        validate_manifest(item)
    item = manifest(); item['limits']['diskMiB'] = 0
    with pytest.raises(ValueError):
        validate_manifest(item)


def test_required_unknown_limit_fails_closed():
    from core.qa.events import require_controls
    with pytest.raises(ValueError, match='disk'):
        require_controls(['disk'], {'disk': dict(status='unknown',requested=256)})
    require_controls(['disk'], {'disk': dict(status='enforced',requested=256,observed=256)})


def test_jsonl_only_exports_allowlisted_bounded_fields():
    from core.qa.events import Reporter
    output = io.StringIO()
    reporter = Reporter(output, 'qa-test', 4096)
    reporter.emit('access.check', decision='denied', reason='outside-grant',
                  credential='secret', path='/home/personal', raw='unbounded secret')
    record = json.loads(output.getvalue())
    assert record['decision'] == 'denied'
    assert 'secret' not in output.getvalue() and '/home' not in output.getvalue()
    for _ in range(100):
        reporter.emit('access.check', reason='x'*4096)
    assert len(output.getvalue().encode()) <= 4096
    schema = json.loads((Path(__file__).resolve().parents[3] /
                         'src/core/qa/schemas/event.v1.schema.json').read_text())
    Draft202012Validator.check_schema(schema)
    for line in output.getvalue().splitlines():
        Draft202012Validator(schema).validate(json.loads(line))


def test_image_proof_pins_publisher_workflow_and_source():
    from core.qa.trust import verify_image
    calls=[]
    def runner(argv):
        calls.append(argv)
        return [{'verificationResult': {'statement': {'subject': []}}}]
    image=dict(reference='ghcr.io/sectoralpha/alphagsm-java-runtime@sha256:'+'a'*64,
               proof='github-attestation', sourceCommit='b'*40, sourceRef='refs/heads/master')
    assert verify_image(image, runner)['status'] == 'verified'
    argv = calls[0]
    assert '--repo' in argv and 'SectorAlpha/AlphaGSM' in argv
    assert '--signer-workflow' in argv and '--cert-oidc-issuer' in argv
    assert 'SectorAlpha/AlphaGSM/.github/workflows/build-runtime-family-images.yml' in argv
    assert '--source-digest' in argv and 'b'*40 in argv
    assert '--source-ref' in argv and '--deny-self-hosted-runners' in argv
    assert '--bundle-from-oci' in argv
    assert verify_image(dict(reference='sha256:'+'a'*64,proof='local-build'),runner)['status'] == 'local-build'
    assert len(calls) == 1
    for ref in ['ghcr.io/evil/image@sha256:'+'a'*64,'ghcr.io/sectoralpha/image:latest']:
        with pytest.raises(ValueError):
            verify_image(dict(image,reference=ref),runner)
    with pytest.raises(ValueError):
        verify_image(image,lambda _: [])


def test_manifest_schema_matches_loader_and_all_control_fields():
    from core.qa.manifest import validate_manifest
    root=Path(__file__).resolve().parents[3] / 'src/core/qa/schemas'
    schema=json.loads((root/'manifest.v1.schema.json').read_text())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(validate_manifest(manifest()))
    item=manifest(); item['image']['proof']='digest-only'
    with pytest.raises(ValueError):
        validate_manifest(item)


def test_unavailable_verifier_blocks_required_image_proof():
    from core.qa.trust import verify_image
    image=dict(reference='ghcr.io/sectoralpha/alphagsm-java-runtime@sha256:'+'a'*64,
               proof='github-attestation',sourceCommit='b'*40,sourceRef='refs/heads/master')
    def missing(_):
        raise FileNotFoundError('credentials or arbitrary private path')
    with pytest.raises(ValueError,match='image-proof-unavailable'):
        verify_image(image,missing)
