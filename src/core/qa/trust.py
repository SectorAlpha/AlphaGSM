"""Delegate signature/provenance verification to the maintained GitHub CLI."""
import json
import re
import subprocess

WORKFLOW = 'SectorAlpha/AlphaGSM/.github/workflows/build-runtime-family-images.yml'
IMAGE = re.compile(r'ghcr\.io/sectoralpha/alphagsm-(?:java-runtime|quake-linux-runtime|service-console-runtime|simple-tcp-runtime|steamcmd-linux-runtime|wine-proton-runtime|docker-runtime)@sha256:[0-9a-f]{64}')


def _run(argv):
    completed = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=120, check=True, text=True)
    if len(completed.stdout) > 1048576:
        raise ValueError('image-proof-unavailable')
    return json.loads(completed.stdout)


def verify_image(image, runner=None):
    reference = image['reference']
    if image['proof'] == 'local-build':
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', reference):
            raise ValueError('immutable-local-image-required')
        return {'status': 'local-build'}
    if image['proof'] != 'github-attestation':
        raise ValueError('image-proof-unavailable')
    if not IMAGE.fullmatch(reference):
        raise ValueError('unapproved-image')
    source = image.get('sourceCommit', '')
    if not re.fullmatch(r'[0-9a-f]{40}', source) or image.get('sourceRef') != 'refs/heads/master':
        raise ValueError('unapproved-source')
    argv = ['gh', 'attestation', 'verify', 'oci://' + reference, '--repo', 'SectorAlpha/AlphaGSM',
            '--signer-workflow', WORKFLOW, '--cert-oidc-issuer', 'https://token.actions.githubusercontent.com',
            '--deny-self-hosted-runners', '--source-digest', source, '--source-ref', 'refs/heads/master',
            '--bundle-from-oci', '--format', 'json']
    try:
        result = (runner or _run)(argv)
        if not isinstance(result, list) or not result:
            raise ValueError('image-proof-unavailable')
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError('image-proof-unavailable') from error
    return {'status': 'verified'}
