"""Observe the existing resolver response without an extra lookup or raw fields."""

import json
import sys

import pytest

from tests.campaign_metadata_fixtures import (
    CAMPAIGN, NS2_CASE, TRIAL, environment, helpers, provenance, records, required,
)


def _resolver(tmp_path, monkeypatch, *, details=None, frozen=False, enabled=True, appid=4920):
    import server.modsupport.workshop as workshop

    required('capture_published_workshop_revision')
    env = environment(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    if not enabled:
        monkeypatch.delenv('ALPHAGSM_CAMPAIGN_METADATA_ONLY')
    monkeypatch.setattr(sys, 'frozen', frozen, raising=False)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    payload = details if details is not None else {
        'publishedfileid': '129599221', 'consumer_app_id': appid, 'file_type': 0,
        'time_updated': 12345, 'title': 'private-title', 'file_url': 'https://private-response/',
        'description': 'private-provider-description', 'creator': 'private-provider-owner'}
    calls = []

    class Resolver:
        def __init__(self, requested_appid):
            calls.append(('init', requested_appid))
            self.metadata = {'129599221': payload}

        def load(self, identifiers):
            calls.append(('load', identifiers))

    monkeypatch.setattr(workshop, '_WorkshopResolver', Resolver)
    result = workshop.resolve_workshop_item_details(['129599221', '129599221'], appid)
    assert result == {'129599221': payload}
    assert result['129599221'] is payload, 'the instrumentation must preserve the actual existing return data'
    assert calls == [('init', appid), ('load', ['129599221'])], 'revision observation adds no resolver requests'
    return records(tmp_path / 'metadata', '.workshop-revision.jsonl')


def test_actual_resolver_retains_only_published_time_updated_from_existing_response(tmp_path, monkeypatch):
    row, = _resolver(tmp_path, monkeypatch)
    assert row['schema_version'] == 1 and row['stream'] == 'workshop-revision'
    assert row['campaign_id'] == CAMPAIGN and row['trial_id'] == TRIAL
    assert row['logical_case'] == NS2_CASE
    assert row['workshop_appid'] == 4920 and row['item_id'] == '129599221'
    assert row['published_revision'] == {'status': 'observed', 'kind': 'published_time_updated', 'value': 12345}
    assert row['downloaded_revision'] == {'status': 'unavailable'}
    assert row['provenance'] == provenance()
    assert set(row) == {'schema_version', 'stream', 'campaign_id', 'trial_id', 'logical_case',
                        'workshop_appid', 'item_id', 'published_revision', 'downloaded_revision', 'provenance'}
    assert 'private-' not in json.dumps(row)


def test_existing_response_without_revision_is_explicitly_unavailable_not_item_id(tmp_path, monkeypatch):
    row, = _resolver(tmp_path, monkeypatch,
        details={'publishedfileid': '129599221', 'consumer_app_id': 4920, 'file_type': 0})
    assert row['published_revision'] == {'status': 'unavailable'}
    assert row['downloaded_revision'] == {'status': 'unavailable'}


@pytest.mark.parametrize('frozen,enabled,appid', [(True, True, 4920), (False, False, 4920),
                                               (False, True, 4940), (False, True, 440)])
def test_revision_bridge_is_source_only_and_scoped_to_opted_in_ns2_resolver(tmp_path, monkeypatch, frozen, enabled, appid):
    assert _resolver(tmp_path, monkeypatch, frozen=frozen, enabled=enabled, appid=appid) == []
