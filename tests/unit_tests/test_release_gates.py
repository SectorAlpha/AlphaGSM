"""Release publication is limited to successful trusted tag pushes."""
from pathlib import Path


def test_manual_tag_dispatch_cannot_bypass_explicit_publication_preflight():
    text = Path('.github/workflows/release.yml').read_text()
    assert "publish: ${{ steps.version.outputs.publish }}" in text
    assert "release: ${{ needs.version.outputs.publish == 'true' }}" in text
    publish = text.split('  publish:', 2)[-1]
    assert "if: needs.version.outputs.publish == 'true'" in publish
    assert 'needs: [version, validate, build, stage]' in publish
    assert 'cancel-in-progress: false' in publish


def test_binary_evidence_uploads_only_verifier_owned_outputs():
    text = Path('.github/workflows/binary.yml').read_text()
    evidence = text.split('      - name: Retain acceptance diagnostics', 1)[1].split('      - name:', 1)[0]
    assert 'binary-evidence/evidence/' in evidence
    assert 'binary-docker-evidence/evidence/' in evidence
    assert '**' not in evidence
    assert 'include-hidden-files: true' not in evidence
    assert '*.secrets.json' not in evidence
    assert 'path: binary-evidence/' not in evidence


def test_dry_runs_never_attest_or_publish():
    text = Path('.github/workflows/release.yml').read_text()
    publish = text.split('\n  publish:\n', 1)[1]
    condition = publish.split('\n', 1)[0].strip()
    # The whole job condition, not a substring: a default-branch dry run must
    # not mint release proof that updaters would accept.
    assert condition == "if: needs.version.outputs.publish == 'true'"
    assert publish.index(condition) < publish.index('actions/attest-build-provenance@')
