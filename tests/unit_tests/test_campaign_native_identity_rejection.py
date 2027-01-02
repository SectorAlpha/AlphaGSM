"""Malformed native identities cannot crash selection or prove a match."""

import json

import pytest

from tests.campaign_metadata_fixtures import child_record, expected, required


@pytest.mark.parametrize('actual_identity,expected_identity', [
    ('null', 'valid'), ('missing', 'valid'), ('null', 'null'), ('missing', 'missing'),
])
def test_ns2_artifact_rejects_null_or_missing_native_game_identity(tmp_path, actual_identity, expected_identity):
    row = child_record()
    binding = expected()
    native = row['selected_runtime']['native_processes'][0]
    if actual_identity == 'null':
        native['game_identity'] = None
    else:
        del native['game_identity']
    expected_native = binding['selected_runtime']['native_processes'][0]
    if expected_identity == 'null':
        expected_native['game_identity'] = None
    elif expected_identity == 'missing':
        del expected_native['game_identity']
    path = tmp_path / 'probe.ns2-engine-http.jsonl'
    path.write_text(json.dumps(row) + '\n')
    assert required('metadata_artifact_paths')(tmp_path, expected=binding) == [], (
        'identity-less records must reject before stable projection; matching malformed expectations cannot prove identity')
