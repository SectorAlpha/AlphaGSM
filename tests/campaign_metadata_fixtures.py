"""Synthetic identities only; no project execution or network fixture setup."""

from copy import deepcopy
import hashlib
import importlib
import json

from tests.helpers import REPO_ROOT


ASA_CASE = 'tests/integration_tests/test_arksurvivalascended.py::test_arksurvivalascended_lifecycle'
NS2_CASE = 'tests/integration_tests/test_ns2server.py::test_ns2server_workshop_loads[docker]'
CAMPAIGN = 'a' * 32
TRIAL = 'b' * 32
CHECKOUT = 'c' * 40
IMAGE = 'sha256:' + 'd' * 64
PROBE = 'e' * 32


def helpers():
    return importlib.import_module('tests.integration_tests.runtime_diagnostics')


def required(name):
    value = getattr(helpers(), name, None)
    assert callable(value), 'missing safe campaign metadata behavior: ' + name
    return value


def provenance():
    return {'checkout_sha': CHECKOUT, 'run_head_sha': CHECKOUT,
            'source_sha256': {relative: hashlib.sha256((REPO_ROOT / relative).read_bytes()).hexdigest()
                              for relative in ('alphagsm', 'src/utils/query.py',
                                               'tests/integration_tests/conftest.py',
                                               'tests/smoke_tests/ns2_workshop.py',
                                               'tests/integration_tests/test_ns2server.py')},
            'runner': {'run_id': '101', 'run_attempt': '1', 'job': 'campaign-proof'}}


def environment(tmp_path, case=NS2_CASE):
    directory = tmp_path / 'metadata'
    directory.mkdir(exist_ok=True)
    return {'ALPHAGSM_DIAGNOSTICS_DIR': str(directory),
            'ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR': str(directory),
            'ALPHAGSM_CAMPAIGN_METADATA_ONLY': '1',
            'ALPHAGSM_CAMPAIGN_ID': CAMPAIGN, 'ALPHAGSM_CAMPAIGN_TRIAL_ID': TRIAL,
            'ALPHAGSM_CAMPAIGN_TRIAL': '1',
            'ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA': CHECKOUT,
            'PYTEST_CURRENT_TEST': case + ' (call)'}


def runtime():
    return {'status': 'observed', 'effective_backend': 'docker',
            'container_name': 'selected-ns2-container', 'game_image_id': IMAGE,
            'native_exit_signal': None,
            'native_processes': [{'pid': 271, 'start_ticks': 9001,
                                  'pid_namespace': 'pid:[4026533000]',
                                  'observed_install_root': '/server',
                                  'native_exit': {'status': 'unavailable', 'signal': None, 'exit_code': None},
                                  'game_identity': {'module': 'ns2server', 'build_id': '123456',
                                                    'map': 'ns2_jambi', 'mod_ids': [format(129599221, 'x')],
                                                    'map_mod_validation': 'unavailable'},
                                  'crash_metadata': [{'kind': 'core', 'present': True,
                                                      'size_bytes': 9, 'mtime_ns': 123}]}]}


def game():
    return {'game_appid': 4940, 'workshop_appid': 4920, 'item_id': '129599221',
            'map': 'ns2_jambi', 'build_id': '123456'}


def child_record(**changes):
    record = {'schema_version': 1, 'stream': 'ns2-engine-http',
              'campaign_id': CAMPAIGN, 'trial_id': TRIAL, 'logical_case': NS2_CASE,
              'probe_id': PROBE, 'phase': 'maplist', 'attempt': 1,
              'outcome': 'failed', 'exception_category': 'http',
              'http_status': 503, 'docker_exit': 1,
              'elapsed_seconds': 0.5, 'remaining_seconds': 299.5,
              'map_matches': None, 'item_matches': None,
              'provenance': provenance(), 'selected_runtime': runtime(),
              'game_identity': game()}
    record.update(deepcopy(changes))
    return record


def expected():
    return {'campaign_id': CAMPAIGN, 'trial_id': TRIAL, 'logical_case': NS2_CASE,
            'provenance': provenance(), 'selected_runtime': runtime(), 'game_identity': game()}


def records(directory, suffix):
    return [json.loads(line) for path in directory.glob('*' + suffix)
            for line in path.read_text().splitlines()]


def asa_install(tmp_path):
    root = tmp_path / 'server'
    (root / 'steamapps').mkdir(parents=True)
    (root / 'steamapps/appmanifest_2430930.acf').write_text(
        '"AppState"\n{\n"appid" "2430930"\n"buildid" "123456"\n'
        '"LastOwner" "private-steam-identity"\n"UserConfig" { "password" "private-manifest" }\n}\n')
    exe = root / 'ShooterGame/Binaries/Win64/ArkAscendedServer.exe'
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b'private-executable-never-read')
    return root
