"""Tests-only RED: NS2 completeness must come from FINAL accepted metadata.

The source-validator boundary is a deliberate synthetic fake in this unit test.
It does not claim to validate schemas or generate any production/campaign proof.
No source validator, game helper, CLI or network operation is invoked.
"""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('task6_final_evidence_subject', HERE / 'task6_campaign.py')
SUBJECT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SUBJECT)

PHASES = ('maplist', 'origin_check', 'change_map', 'map_query', 'finalorigin')
SELECTIONS = ('finalempty', 'revisiononly', 'norevision',
              'missing_maplist', 'missing_origin_check', 'missing_change_map',
              'missing_map_query', 'missing_finalorigin', 'allrequiredcomplete')


def _write_rows(path, rows):
    path.write_text(''.join(json.dumps(row, sort_keys=True) + '\n' for row in rows), encoding='utf-8')
    return path


def _synthetic_context():
    """Unit-local values only; these are not source/runtime attestation results."""
    campaign, trial = 'a' * 32, 'b' * 32
    case = SUBJECT.CASES['ns2']
    image = 'sha256:' + 'c' * 64
    provenance = {'checkout_sha': 'd' * 40, 'run_head_sha': 'e' * 40,
                  'source_sha256': {'tests/smoke_tests/ns2_workshop.py': 'f' * 64},
                  'runner': {'run_id': '101', 'run_attempt': '1', 'job': 'unit-boundary-only'}}
    runtime = {'status': 'observed', 'effective_backend': 'docker',
               'container_name': 'unit-only-ns2', 'game_image_id': image,
               'native_exit_signal': None, 'native_processes': []}
    game = {'game_appid': 4940, 'workshop_appid': 4920, 'item_id': '129599221',
            'map': 'ns2_jambi', 'build_id': '123456'}
    published = {'status': 'observed', 'kind': 'published_time_updated', 'value': 12345}
    config = {'game': 'ns2', 'campaign_id': campaign, 'trial_id': trial, 'game_image_id': image}
    common = {'schema_version': 1, 'campaign_id': campaign, 'trial_id': trial,
              'logical_case': case, 'provenance': provenance}
    revision = dict(common, stream='workshop-revision', workshop_appid=4920,
                    item_id='129599221', published_revision=published,
                    downloaded_revision={'status': 'unavailable'})
    engine = []
    for index, phase in enumerate(PHASES, 1):
        semantic = phase in ('origin_check', 'map_query', 'finalorigin')
        engine.append(dict(common, stream='ns2-engine-http', probe_id=format(index, '032x'),
                           phase=phase, attempt=1, outcome='succeeded', exception_category=None,
                           http_status=200 if phase in ('maplist', 'change_map') else None,
                           docker_exit=0 if phase in ('maplist', 'change_map') else None,
                           elapsed_seconds=0.25, remaining_seconds=299.0,
                           map_matches=True if semantic else None,
                           item_matches=True if phase in ('origin_check', 'finalorigin') else None,
                           selected_runtime=runtime, game_identity=game,
                           published_revision=published, downloaded_revision={'status': 'unavailable'}))
    return config, provenance, runtime, game, revision, engine


@pytest.mark.parametrize('selection', SELECTIONS, ids=SELECTIONS)
def test_ns2_final_selector_acceptance_controls_completeness(tmp_path, monkeypatch, selection):
    """A complete first pass cannot promote absent/incomplete second-pass evidence."""
    config, provenance, runtime, game, revision, engine = _synthetic_context()
    private = tmp_path / 'private-input'
    private.mkdir()
    output = tmp_path / 'artifact'
    output.mkdir()
    SUBJECT.write_json(output / 'prestart.json', {
        'schema_version': 1, 'stream': 'task6-prestart', 'status': 'observed',
        'campaign_id': config['campaign_id'], 'trial_id': config['trial_id'], 'trial': 1,
        'identity': {'build_id': game['build_id']}, 'installed_build': None})
    revision_path = _write_rows(private / 'unit.workshop-revision.jsonl', [revision])
    phase_paths = {row['phase']: _write_rows(private / (row['phase'] + '.ns2-engine-http.jsonl'), [row])
                   for row in engine}
    first_pass = [revision_path, *phase_paths.values()]
    # This file is never returned by the simulated validator, and must never be staged/uploaded.
    rejected = _write_rows(private / 'doctor-private.json', [{'unit_only_private': 'never-stage-this'}])

    if selection == 'finalempty':
        final_names = []
    elif selection == 'revisiononly':
        final_names = [revision_path.name]
    elif selection == 'norevision':
        final_names = [path.name for path in phase_paths.values()]
    elif selection.startswith('missing_'):
        missing = selection.removeprefix('missing_')
        final_names = [revision_path.name, *[path.name for phase, path in phase_paths.items() if phase != missing]]
    else:
        assert selection == 'allrequiredcomplete'
        final_names = [path.name for path in first_pass]

    calls = []

    def source_validator_boundary(directory, *, expected):
        """Mock ONLY the source selector boundary; no real validation is bypassed outside this unit."""
        directory = Path(directory)
        calls.append((directory, deepcopy(expected)))
        if len(calls) == 1:
            assert directory == private
            return first_pass
        assert len(calls) == 2, 'the controller must not retry metadata selection for success'
        assert directory == tmp_path / 'target-selection'
        assert {path.name for path in directory.iterdir()} == {path.name for path in first_pass}
        assert not (directory / rejected.name).exists()
        return [directory / name for name in final_names]

    fake_source_helpers = SimpleNamespace(
        _source_identity=lambda _env: deepcopy(provenance),
        _selected_runtime=lambda _env, _snapshot: deepcopy(runtime),
        metadata_artifact_paths=source_validator_boundary,
    )
    monkeypatch.setattr(SUBJECT, 'source_helpers', lambda: fake_source_helpers)
    result = SUBJECT.stage_metadata(config, {'ALPHAGSM_DIAGNOSTICS_DIR': str(private)}, output)

    # Verify the two actual caller/validator boundaries and only FINAL accepted artifact paths.
    assert len(calls) == 2
    assert calls[0][0] == private and calls[1][0] == tmp_path / 'target-selection'
    expected = {'campaign_id': config['campaign_id'], 'trial_id': config['trial_id'],
                'logical_case': SUBJECT.CASES['ns2'], 'provenance': provenance,
                'selected_runtime': runtime, 'game_identity': game}
    assert calls[0][1] == calls[1][1] == expected
    staged = output / 'validated'
    assert staged.is_dir()
    assert {path.name for path in staged.iterdir()} == set(final_names)
    for path in staged.iterdir():
        assert path.read_bytes() == (private / path.name).read_bytes()
    assert not (staged / rejected.name).exists()
    assert 'never-stage-this' not in ''.join(path.read_text() for path in staged.iterdir())

    complete = selection == 'allrequiredcomplete'
    assert result == ('validated_metadata_requires_root_review' if complete else 'partial_metadata_stop'), (
        'NS2 availability must be derived from FINAL accepted observed revision plus all five '
        'successful engine phases, not complete first-pass rows')
    assert SUBJECT.execution_status(0, result) == (0 if complete else 2), (
        'a raw pytest pass with missing final safe evidence must not become workflow success')
