"""Task6 RED controls for fixed-build identities and safe artifact publication."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from tests.campaign_metadata_fixtures import (
    ASA_CASE, asa_install, child_record, environment, expected, helpers,
    provenance, required,
)


def test_asa_reader_observes_exact_ascended_app_build_and_only_root_executable_stats(tmp_path, monkeypatch):
    reader = required('read_asa_installed_build')
    root = asa_install(tmp_path)
    manifest = root / 'steamapps/appmanifest_2430930.acf'
    original_open = Path.open
    opened = []

    def guarded(path, *args, **kwargs):
        opened.append(path)
        assert path == manifest, 'only the exact public app manifest may be opened'
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded)
    result = reader(root)
    assert result['status'] == 'observed'
    assert result['module'] == 'arksurvivalascended'
    assert result['appid'] == 2430930 and result['build_id'] == '123456'
    assert set(result) == {'status', 'module', 'appid', 'build_id', 'install', 'executable'}
    assert result['install'] == {'device': root.stat().st_dev, 'inode': root.stat().st_ino}
    executable = root / 'ShooterGame/Binaries/Win64/ArkAscendedServer.exe'
    info = executable.stat()
    assert result['executable'] == {'device': info.st_dev, 'inode': info.st_ino,
                                    'size_bytes': info.st_size, 'mtime_ns': info.st_mtime_ns}
    assert opened == [manifest]
    assert 'private-' not in json.dumps(result) and str(root) not in json.dumps(result)


@pytest.mark.parametrize('body', [
    '"AppState" { "appid" "376030" "buildid" "123456" }',
    '"AppState" { "appid" "2430930" }',
    '"AppState" { "appid" "2430930" "buildid" "private-build" }',
    '"AppState" { "appid" "2430930" "buildid" "1" "buildid" "2" }',
    '"AppState" { "appid" "376030" "appid" "2430930" "buildid" "1" }',
    '"UserConfig" { "appid" "2430930" "buildid" "1" }',
    '"AppState" { "appid" "2430930" "buildid" "' + '9' * 21 + '" }',
    '"AppState" { "appid" "2430930" "buildid" "1" ' + ' ' * 16384 + '}',
])
def test_asa_reader_refuses_wrong_app_unbounded_or_ambiguous_build(tmp_path, body):
    reader = required('read_asa_installed_build')
    root = asa_install(tmp_path)
    (root / 'steamapps/appmanifest_2430930.acf').write_text(body)
    assert reader(root)['status'] == 'unavailable'


@pytest.mark.parametrize('component', ['root', 'steamapps', 'manifest', 'executable', 'executable-parent'])
def test_asa_reader_refuses_symlinks_even_when_target_stays_inside_known_root(tmp_path, component):
    reader = required('read_asa_installed_build')
    root = asa_install(tmp_path)
    target = {'root': root, 'steamapps': root / 'steamapps',
              'manifest': root / 'steamapps/appmanifest_2430930.acf',
              'executable': root / 'ShooterGame/Binaries/Win64/ArkAscendedServer.exe',
              'executable-parent': root / 'ShooterGame/Binaries/Win64'}[component]
    destination = target.with_name(target.name + '-actual')
    target.rename(destination)
    target.symlink_to(destination, target_is_directory=destination.is_dir())
    assert reader(root)['status'] == 'unavailable'


@pytest.mark.parametrize('root', [None, True, 2430930, {}, [], 'relative/server'])
def test_asa_reader_refuses_invalid_or_relative_roots(root):
    assert required('read_asa_installed_build')(root)['status'] == 'unavailable'


def test_asa_capture_keeps_stock_mod_identity_explicit_and_does_not_mutate_launch_ledger(tmp_path, monkeypatch):
    capture = required('capture_asa_build')
    root = asa_install(tmp_path)
    env = environment(tmp_path, ASA_CASE)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    launch = tmp_path / 'actual.launch'
    original = {'effective_backend': 'docker', 'family': 'wine-proton', 'game_image_id': 'observed',
                'process_adapter': None, 'os': 'Linux', 'architecture': 'x86_64', 'python_version': '3.10'}
    launch.write_text(json.dumps(original) + '\n')
    before = launch.read_bytes()
    result = capture(env, root, stock_no_mods=True)
    assert result['stream'] == 'installed-build'
    assert result['logical_case'] == ASA_CASE
    assert result['game_identity']['build_id'] == '123456'
    assert result['mod_identity'] == {'status': 'stock_no_mods', 'workshop_appid': None, 'item_ids': []}
    assert result['provenance'] == provenance()
    assert launch.read_bytes() == before
    assert 'private-' not in json.dumps(result)


@pytest.mark.parametrize('details,expected_revision', [
    ({'publishedfileid': '129599221', 'consumer_app_id': 4920, 'time_updated': 12345},
     {'status': 'observed', 'kind': 'published_time_updated', 'value': 12345}),
    ({'publishedfileid': '129599221', 'consumer_app_id': 4920}, {'status': 'unavailable'}),
    ({'publishedfileid': '129599221', 'consumer_app_id': 4940, 'time_updated': 12345}, {'status': 'unavailable'}),
    ({'publishedfileid': 'another-item', 'consumer_app_id': 4920, 'time_updated': 12345}, {'status': 'unavailable'}),
    ({'publishedfileid': '129599221', 'consumer_app_id': 4920, 'time_updated': True}, {'status': 'unavailable'}),
])
def test_published_revision_is_only_observed_resolver_metadata_never_item_id(details, expected_revision):
    result = required('published_workshop_revision')(details, item_id='129599221')
    assert result == expected_revision


def test_metadata_artifacts_accept_validated_fixed_stream_and_reject_rich_doctor_json(tmp_path):
    select = required('metadata_artifact_paths')
    good = tmp_path / 'trial.ns2-engine-http.jsonl'
    good.write_text(json.dumps(child_record()) + '\n')
    (tmp_path / 'doctor-query.json').write_text(json.dumps({'schema_version': 1, 'status': 'failed',
                                                         'checks': [], 'configuration': 'private-doctor'}))
    (tmp_path / 'arbitrary.jsonl').write_text(json.dumps({'private': 'private-event'}))
    assert select(tmp_path, expected=expected()) == [good]


@pytest.mark.parametrize('damage', ['symlink', 'directory-symlink', 'size', 'count', 'unknown-field',
                                   'bad-json', 'wrong-campaign', 'wrong-trial', 'wrong-source',
                                   'wrong-checkout', 'wrong-image', 'wrong-build', 'wrong-shape'])
def test_metadata_publication_refuses_untrusted_or_unbounded_streams(tmp_path, damage):
    select = required('metadata_artifact_paths')
    directory = tmp_path / 'metadata'
    directory.mkdir()
    row = child_record()
    if damage == 'unknown-field':
        row['headers'] = {'Authorization': 'private-header'}
    if damage in ('wrong-campaign', 'wrong-trial'):
        row[damage.replace('wrong-', '') + '_id'] = '0' * 32
    if damage == 'wrong-source':
        row['provenance']['source_sha256']['tests/smoke_tests/ns2_workshop.py'] = '0' * 64
    if damage == 'wrong-checkout':
        row['provenance']['checkout_sha'] = '0' * 40
    if damage == 'wrong-image':
        row['selected_runtime']['game_image_id'] = 'sha256:' + '0' * 64
    if damage == 'wrong-build':
        row['game_identity']['build_id'] = '999'
    if damage == 'wrong-shape':
        row = [row]
    text = json.dumps(row) + '\n'
    if damage == 'bad-json':
        text = '{private-invalid'
    if damage == 'size':
        text += ' ' * (64 * 1024 + 1)
    if damage == 'count':
        text *= 65
    path = directory / 'trial.ns2-engine-http.jsonl'
    path.write_text(text)
    if damage == 'symlink':
        outside = tmp_path / 'outside'
        path.rename(outside)
        path.symlink_to(outside)
    if damage == 'directory-symlink':
        alias = tmp_path / 'alias'
        alias.symlink_to(directory, target_is_directory=True)
        directory = alias
    assert select(directory, expected=deepcopy(expected())) == []
