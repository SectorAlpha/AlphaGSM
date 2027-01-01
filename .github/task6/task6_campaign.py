"""External Task6 controller/pytest plugin. DRAFT: GitHub controls + Root review required.

No source edits, game queries, extra resolver requests, timeout overrides, or retries.
CLI and plugin execute only in the future isolated GitHub campaign job.
"""
import ast
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

CASES = {
    'asa': 'tests/integration_tests/test_arksurvivalascended.py::test_arksurvivalascended_lifecycle',
    'ns2': 'tests/integration_tests/test_ns2server.py::test_ns2server_workshop_loads[docker]',
}
APIS = ('read_asa_installed_build', 'capture_asa_build', 'campaign_event',
        'Ns2ProbeRecorder', 'validate_ns2_child_record', 'metadata_artifact_paths',
        'published_workshop_revision', 'capture_published_workshop_revision')
CONFIG_KEYS = {'schema_version', 'mode', 'campaign_id', 'game', 'source_sha', 'source_tree',
               'unit_green_sha', 'job_image', 'job_image_id', 'game_image', 'game_image_id',
               'approved_proof_sha256', 'trial', 'trial_id', 'reserved_parent_sha',
               'reservations', 'baseline'}
_STATE = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='ascii') as handle:
        handle.write(canonical(value).decode('ascii') + '\n')


def bounded_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise ValueError('metadata_unavailable')
    return json.loads(path.read_bytes())


def validate_config(config, *, execute=False):
    if not isinstance(config, dict) or set(config) != CONFIG_KEYS:
        raise ValueError('invalid_configuration')
    if type(config['schema_version']) is not int or config['schema_version'] != 1 or config['mode'] not in ('disabled', 'proof', 'execute'):
        raise ValueError('invalid_configuration')
    if config['mode'] == 'disabled' and not execute:
        return config
    for name in ('source_sha', 'source_tree', 'unit_green_sha'):
        if not isinstance(config[name], str) or not re.fullmatch('[a-f0-9]{40}', config[name]):
            raise ValueError('source_identity_unavailable')
    if config['source_sha'] != config['unit_green_sha']:
        raise ValueError('source_not_green')
    for name in ('job_image_id', 'game_image_id'):
        if not isinstance(config[name], str) or not re.fullmatch('sha256:[a-f0-9]{64}', config[name]):
            raise ValueError('image_identity_unavailable')
    repositories = {'asa': 'wine-proton', 'ns2': 'steamcmd-linux'}
    if config['game'] not in CASES:
        raise ValueError('invalid_game')
    refs = {'job_image': 'ghcr.io/sectoralpha/alphagsm-integration-test',
            'game_image': 'ghcr.io/sectoralpha/alphagsm-' + repositories[config['game']] + '-runtime'}
    for name, repository in refs.items():
        if not isinstance(config[name], str) or not re.fullmatch(re.escape(repository) + '@sha256:[a-f0-9]{64}', config[name]):
            raise ValueError('unpinned_image')
    if not isinstance(config['campaign_id'], str) or not re.fullmatch('[a-f0-9]{32}', config['campaign_id']):
        raise ValueError('invalid_campaign')
    if execute:
        if config['mode'] != 'execute' or os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
            raise ValueError('execution_not_authorized')
        if type(config['trial']) is not int or not 1 <= config['trial'] <= 3:
            raise ValueError('trial_limit')
        if not isinstance(config['trial_id'], str) or not re.fullmatch('[a-f0-9]{32}', config['trial_id']):
            raise ValueError('invalid_trial')
        if not isinstance(config['reserved_parent_sha'], str) or not re.fullmatch('[a-f0-9]{40}', config['reserved_parent_sha']):
            raise ValueError('reservation_unavailable')
        rows = config['reservations']
        if (not isinstance(rows, list) or len(rows) != config['trial'] or
                any(not isinstance(row, dict) or set(row) != {'trial', 'trial_id'} for row in rows)):
            raise ValueError('reservation_unavailable')
        if any(type(row['trial']) is not int for row in rows) or [row['trial'] for row in rows] != list(range(1, config['trial'] + 1)):
            raise ValueError('reservation_unavailable')
        ids = [row['trial_id'] for row in rows]
        if (any(not isinstance(value, str) or not re.fullmatch('[a-f0-9]{32}', value) for value in ids)
                or len(set(ids)) != len(ids) or ids[-1] != config['trial_id']):
            raise ValueError('reservation_unavailable')
        if not isinstance(config['approved_proof_sha256'], str) or not re.fullmatch('[a-f0-9]{64}', config['approved_proof_sha256']):
            raise ValueError('proof_not_reviewed')
        if config['trial'] > 1 and not isinstance(config['baseline'], dict):
            raise ValueError('baseline_unavailable')
        if config['trial'] == 1 and config['baseline'] is not None:
            raise ValueError('trial_one_baseline_must_be_observed')
    return config


def command_output(command, *, cwd=None):
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('identity_check_failed') from None
    if result.returncode:
        raise ValueError('identity_check_failed')
    return result.stdout.strip()


def reservation_parent(controller):
    commits = command_output(['git', 'rev-list', '--parents', '-n', '1', 'HEAD'], cwd=controller).split()
    if len(commits) != 2 or any(not re.fullmatch('[a-f0-9]{40}', value) for value in commits):
        raise ValueError('reservation_requires_single_parent')
    return commits[1]


def source_proof(config, source, helper):
    source = Path(source)
    head = command_output(['git', 'rev-parse', 'HEAD'], cwd=source)
    tree = command_output(['git', 'rev-parse', 'HEAD^{tree}'], cwd=source)
    dirty = command_output(['git', 'status', '--porcelain', '--untracked-files=all'], cwd=source)
    if head != config['source_sha'] or tree != config['source_tree'] or dirty:
        raise ValueError('source_checkout_mismatch')
    document = ast.parse((source / 'tests/integration_tests/runtime_diagnostics.py').read_text())
    available = {node.name for node in document.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    if not set(APIS) <= available:
        raise ValueError('metadata_contract_unimplemented')
    job_container = os.environ.get('TASK6_JOB_CONTAINER_ID', '')
    if not re.fullmatch('[a-f0-9]{12,64}', job_container):
        raise ValueError('job_container_unavailable')
    job_id = command_output(['docker', 'inspect', '--type', 'container', '--format', '{{.Image}}', job_container])
    game_id = command_output(['docker', 'image', 'inspect', '--format', '{{.Id}}', config['game_image']])
    if job_id != config['job_image_id'] or game_id != config['game_image_id']:
        raise ValueError('observed_image_mismatch')
    return {'schema_version': 1, 'stream': 'task6-source-proof', 'source_sha': head,
            'source_tree': tree, 'tracked_and_untracked_clean': True,
            'job_image': config['job_image'], 'job_image_id': job_id,
            'game_image': config['game_image'], 'game_image_id': game_id,
            'game': config['game'], 'logical_case': CASES[config['game']],
            'controller_sha256': {name: hashlib.sha256(path.read_bytes()).hexdigest()
                 for name, path in {
                    'task6_campaign.py': Path(helper),
                    'test_task6_campaign_control.py': Path(helper).parent / 'test_task6_campaign_control.py',
                    'task6-live-campaign.yml': Path(helper).parent.parent / 'workflows/task6-live-campaign.yml'
                 }.items()}}


def source_helpers():
    return importlib.import_module('tests.integration_tests.runtime_diagnostics')


def plugin_state():
    global _STATE
    if _STATE is None:
        config = validate_config(bounded_json(os.environ['TASK6_CONFIG_PATH']), execute=True)
        _STATE = {'config': config, 'output': Path(os.environ['TASK6_OUTPUT']),
                  'work': Path(os.environ['ALPHAGSM_WORK_DIR']).resolve(), 'root': None,
                  'starts': 0, 'phases': {}, 'original': None}
    return _STATE


def safe_install_root(value, state):
    if not isinstance(value, (str, Path)) or not Path(value).is_absolute():
        raise ValueError('install_identity_unavailable')
    path = Path(value)
    path.resolve(strict=True).relative_to(state['work'])
    if any(candidate.is_symlink() for candidate in [path, *path.parents]):
        raise ValueError('install_identity_unavailable')
    return path


def published_revision(env):
    expected = source_helpers()._source_identity(env)
    rows = []
    directory = Path(env['ALPHAGSM_DIAGNOSTICS_DIR'])
    keys = {'schema_version', 'stream', 'campaign_id', 'trial_id', 'logical_case',
            'workshop_appid', 'item_id', 'published_revision', 'downloaded_revision', 'provenance'}
    files = list(directory.glob('*.workshop-revision.jsonl'))
    if len(files) > 64:
        raise ValueError('revision_unavailable')
    for path in files:
        if path.is_symlink() or path.stat().st_size > 65536:
            raise ValueError('revision_unavailable')
        lines = path.read_bytes().splitlines()
        if len(lines) > 64:
            raise ValueError('revision_unavailable')
        for line in lines:
            row = json.loads(line)
            if (not isinstance(row, dict) or set(row) != keys or row['schema_version'] != 1 or
                    row['stream'] != 'workshop-revision' or row['campaign_id'] != env['ALPHAGSM_CAMPAIGN_ID'] or
                    row['trial_id'] != env['ALPHAGSM_CAMPAIGN_TRIAL_ID'] or row['logical_case'] != CASES['ns2'] or
                    row['provenance'] != expected or row['workshop_appid'] != 4920 or row['item_id'] != '129599221' or
                    row['downloaded_revision'] != {'status': 'unavailable'}):
                raise ValueError('revision_unavailable')
            revision = row['published_revision']
            if (not isinstance(revision, dict) or set(revision) != {'status', 'kind', 'value'} or
                    revision['status'] != 'observed' or revision['kind'] != 'published_time_updated' or
                    type(revision['value']) is not int or not 0 < revision['value'] < 2**63):
                raise ValueError('revision_unavailable')
            rows.append(revision['value'])
    if not rows or len(set(rows)) != 1:
        raise ValueError('revision_unavailable')
    return {'status': 'observed', 'kind': 'published_time_updated', 'value': rows[0]}


def installed_identity(env, root, game, state):
    helpers = source_helpers()
    if game == 'asa':
        observed = helpers.read_asa_installed_build(root)
        if observed.get('status') != 'observed' or observed.get('appid') != 2430930:
            raise ValueError('build_unavailable')
        state['safe_build'] = observed
        return {'game_appid': 2430930, 'build_id': observed['build_id'], 'map': 'TheIsland_WP',
                'mod_status': 'stock_no_mods', 'workshop_appid': None, 'item_id': None,
                'published_revision': {'status': 'inapplicable'},
                'downloaded_revision': {'status': 'inapplicable'}}
    # Reuse existing bounded public NS2 parser; never manufacture a launch identity.
    # This sentinel selects only its known installed executable reader, no process or Docker probe.
    for relative in ('steamapps', 'steamapps/appmanifest_4940.acf', 'x64', 'x64/server_linux'):
        if (root / relative).is_symlink():
            raise ValueError('build_unavailable')
    observed = helpers.observe_native_install(['x64/server_linux'], str(root))
    build = (observed or {}).get('game_identity', {}).get('build_id')
    if not isinstance(build, str) or not re.fullmatch('[0-9]{1,20}', build):
        raise ValueError('build_unavailable')
    return {'game_appid': 4940, 'build_id': build, 'map': 'ns2_jambi', 'mod_status': 'workshop',
            'workshop_appid': 4920, 'item_id': '129599221', 'published_revision': published_revision(env),
            'downloaded_revision': {'status': 'unavailable'}}


def before_start(env, state):
    state['starts'] += 1
    if state['starts'] != 1:
        raise RuntimeError('task6_duplicate_native_start')
    status, identity = 'unavailable', None
    try:
        root = safe_install_root(state['root'], state)
        identity = installed_identity(env, root, state['config']['game'], state)
        baseline = state['config']['baseline']
        status = 'observed' if baseline is None or baseline == identity else 'changed'
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        status = 'unavailable'
    write_json(state['output'] / 'prestart.json', {'schema_version': 1, 'stream': 'task6-prestart',
               'campaign_id': state['config']['campaign_id'], 'trial_id': state['config']['trial_id'],
               'trial': state['config']['trial'], 'status': status, 'identity': identity,
               'installed_build': state.get('safe_build')})
    if status != 'observed':
        raise RuntimeError('task6_prestart_' + status)


def pytest_collection_modifyitems(session, config, items):
    del session, config
    state = plugin_state()
    if [item.nodeid for item in items] != [CASES[state['config']['game']]]:
        import pytest
        raise pytest.UsageError('task6_exactly_one_case_required')


def pytest_runtest_setup(item):
    state = plugin_state()
    original = item.module.run_and_assert_ok
    state['original'] = original

    def guarded(env, *args, **kwargs):
        operation = args[1] if len(args) >= 2 else None
        if operation == 'setup' and len(args) >= 5:
            state['root'] = args[4]
        if operation == 'start':
            before_start(env, state)
        result = original(env, *args, **kwargs)
        if operation == 'dump' and state['config']['game'] == 'asa' and result.returncode == 0:
            # Existing dump only, held in memory. Never serialize or print its contents.
            data = json.loads(result.stdout)
            state['root'] = data.get('dir')
            if data.get('map') != 'TheIsland_WP':
                raise RuntimeError('task6_stock_map_mismatch')
        return result

    item.module.run_and_assert_ok = guarded


def pytest_runtest_teardown(item, nextitem):
    del nextitem
    state = plugin_state()
    if state['original'] is not None:
        item.module.run_and_assert_ok = state['original']


def pytest_runtest_logreport(report):
    state = plugin_state()
    if report.nodeid != CASES[state['config']['game']] or report.when not in ('setup', 'call', 'teardown'):
        return
    if report.outcome not in ('passed', 'failed', 'skipped'):
        return
    state['phases'][report.when] = report.outcome
    # Fixed phase/outcome enums only. No longrepr, sections, output or exception values.
    path = state['output'] / 'pytest-phases.json'
    temporary = state['output'] / 'pytest-phases.tmp'
    temporary.write_bytes(canonical({'schema_version': 1, 'stream': 'task6-pytest-phases',
                          'phases': state['phases']}) + b'\n')
    temporary.replace(path)


def stage_metadata(config, env, output):
    helpers = source_helpers()
    prestart = bounded_json(output / 'prestart.json') if (output / 'prestart.json').exists() else None
    if prestart is None or prestart.get('status') != 'observed':
        return 'prestart_unavailable_or_changed'
    identity = prestart['identity']
    runtime = helpers._selected_runtime(env, {'processes': []})
    if runtime.get('status') != 'observed' or runtime.get('game_image_id') != config['game_image_id']:
        return 'runtime_unavailable'
    game_identity = ({'game_appid': 4940, 'workshop_appid': 4920, 'item_id': '129599221',
                      'map': 'ns2_jambi', 'build_id': identity['build_id']} if config['game'] == 'ns2'
                     else prestart['installed_build'])
    expected = {'campaign_id': config['campaign_id'], 'trial_id': config['trial_id'],
                'logical_case': CASES[config['game']], 'provenance': helpers._source_identity(env),
                'selected_runtime': runtime, 'game_identity': game_identity}
    directory = Path(env['ALPHAGSM_DIAGNOSTICS_DIR'])
    # First ask the source validator for bound fixed streams; never open arbitrary doctor JSON.
    selected = helpers.metadata_artifact_paths(directory, expected=expected)
    retained = []
    fixed = []
    for path in selected:
        path = Path(path)
        if path.parent != directory or path.is_symlink() or not path.is_file():
            raise ValueError('artifact_selector_contract_failure')
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        if any(row.get('stream') in ('installed-build', 'campaign', 'ns2-engine-http', 'workshop-revision')
               for row in rows):
            fixed.append(path)
            retained.extend(rows)
    candidate = output.parent / 'target-selection'
    candidate.mkdir()
    for path in fixed:
        shutil.copyfile(path, candidate / path.name)
    if config['game'] == 'asa':
        boundaries = [row for row in retained if row.get('stream') == 'campaign']
        phases = [row.get('phase') for row in boundaries]
        target = [row.get('command_id') for row in boundaries if row.get('phase') == 'target_query_begin']
        if (sorted(phases) != sorted(['readiness_complete', 'status_complete', 'target_query_begin']) or
                len(target) != 1 or not isinstance(target[0], str) or
                not re.fullmatch('[a-f0-9]{32}', target[0])):
            # A readiness/setup failure is not the target failed post-readiness query.
            evidence = 'target_boundary_unavailable'
        else:
            expected['target_command_id'] = target[0]
            protocol = list(directory.glob(target[0] + '-*.protocol.jsonl'))
            failures = list(directory.glob(target[0] + '-*.failure.jsonl'))
            if len(protocol) + len(failures) > 64:
                evidence = 'target_metadata_limit_exceeded'
            else:
                row_count = 0
                for path in protocol + failures:
                    # Private input only; source strict schema validation happens before artifact staging.
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                        raise ValueError('target_metadata_unavailable')
                    lines = path.read_bytes().splitlines()
                    if len(lines) > (16 if path.name.endswith('.protocol.jsonl') else 64):
                        raise ValueError('target_metadata_limit_exceeded')
                    row_count += len(lines)
                    if row_count > 64:
                        raise ValueError('target_metadata_limit_exceeded')
                    shutil.copyfile(path, candidate / path.name)
                evidence = 'validated_metadata_requires_root_review'
    else:
        # Native identity is present in strict NS2 engine rows. Canonical legacy failure rows
        # need the supplemental source-validator contract before they can leave the private directory.
        for path in selected:
            if Path(path).name.endswith('.failure.jsonl'):
                shutil.copyfile(path, candidate / Path(path).name)
        evidence = 'partial_metadata_stop'
    # Required supplemental TDD contract: canonical Task4 protocol/failure schemas with actual
    # target_command_id, source SHA and source hash binding. NO fallback if absent/rejected.
    verified = helpers.metadata_artifact_paths(candidate, expected=expected)
    destination = output / 'validated'
    destination.mkdir()
    final_rows = []
    for path in verified:
        path = Path(path)
        if path.parent != candidate or path.is_symlink() or not path.is_file():
            raise ValueError('artifact_selector_contract_failure')
        final_rows.extend(json.loads(line) for line in path.read_bytes().splitlines())
        shutil.copyfile(path, destination / path.name)
    if config['game'] == 'asa' and evidence == 'validated_metadata_requires_root_review':
        target = expected['target_command_id']
        if (not any(row.get('stream') == 'installed-build' for row in final_rows) or
                not any(row.get('protocol') == 'source_rcon' and row.get('operation') == 'query' and
                        row.get('command_id') == target for row in final_rows)):
            evidence = 'target_protocol_unavailable'
    elif config['game'] == 'ns2':
        required_phases = {'maplist', 'origin_check', 'change_map', 'map_query', 'finalorigin'}
        succeeded_phases = {row.get('phase') for row in final_rows
                            if row.get('stream') == 'ns2-engine-http' and row.get('outcome') == 'succeeded'}
        observed_revision = any(row.get('stream') == 'workshop-revision' and
                                row.get('published_revision', {}).get('status') == 'observed'
                                for row in final_rows)
        evidence = ('validated_metadata_requires_root_review'
                    if observed_revision and required_phases <= succeeded_phases
                    else 'partial_metadata_stop')
    return evidence


def execution_status(raw_exit, evidence):
    if raw_exit < 0:
        return 1
    if raw_exit:
        return raw_exit
    return 0 if evidence == 'validated_metadata_requires_root_review' else 2


def main():
    mode, config_path, source_path, output_path = sys.argv[1:]
    if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        raise ValueError('repeated_workflow_attempt')
    config = validate_config(bounded_json(config_path), execute=mode == 'execute')
    output = Path(output_path)
    output.mkdir(parents=True, exist_ok=True)
    proof = source_proof(config, source_path, __file__)
    write_json(output / 'source-proof.json', proof)
    if mode == 'proof':
        return 0
    if mode != 'execute' or hashlib.sha256(canonical(proof)).hexdigest() != config['approved_proof_sha256']:
        raise ValueError('proof_not_reviewed')
    controller_parent = reservation_parent(Path(config_path).resolve().parents[2])
    if controller_parent != config['reserved_parent_sha']:
        raise ValueError('reservation_parent_mismatch')
    helpers = source_helpers()
    if any(not callable(getattr(helpers, name, None)) for name in APIS):
        raise ValueError('metadata_contract_unimplemented')
    env = os.environ.copy()
    env.update(ALPHAGSM_RUN_INTEGRATION='1', ALPHAGSM_RUN_STEAMCMD='1',
               ALPHAGSM_TEST_RUNTIME_BACKEND='docker', ALPHAGSM_CAMPAIGN_METADATA_ONLY='1',
               ALPHAGSM_CAMPAIGN_ID=config['campaign_id'], ALPHAGSM_CAMPAIGN_TRIAL_ID=config['trial_id'],
               ALPHAGSM_CAMPAIGN_TRIAL=str(config['trial']),
               ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA=proof['source_sha'],
               TASK6_CONFIG_PATH=str(Path(config_path).resolve()), TASK6_OUTPUT=str(output.resolve()),
               PYTEST_ADDOPTS='')
    env.pop('ALPHAGSM_BINARY', None)
    env.pop('ALPHAGSM_NS2SERVER_WORKSHOP_COLLECTION', None)
    env.update(ALPHAGSM_NS2SERVER_WORKSHOP_ITEM='129599221',
               ALPHAGSM_NS2SERVER_WORKSHOP_LOAD_ITEM='129599221', ALPHAGSM_NS2SERVER_WORKSHOP_MAP='ns2_jambi')
    env['ALPHAGSM_BACKEND_DOCKER_IMAGE_WINE_PROTON' if config['game'] == 'asa'
        else 'ALPHAGSM_BACKEND_DOCKER_IMAGE_STEAMCMD_LINUX'] = config['game_image']
    directory = output.parent / 'private-metadata'
    directory.mkdir()
    env.update(ALPHAGSM_DIAGNOSTICS_DIR=str(directory), ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR=str(directory),
               ALPHAGSM_CI_OBSERVATIONS=str(output.parent / 'private-observations'))
    # Reservation was durably consumed by Root before publication. This records the sole invocation boundary.
    write_json(output / 'invocation.json', {'schema_version': 1, 'stream': 'task6-invocation',
               'campaign_id': config['campaign_id'], 'trial_id': config['trial_id'], 'trial': config['trial'],
               'game': config['game'], 'logical_case': CASES[config['game']], 'status': 'invoking',
               'controller_sha': os.environ['GITHUB_SHA'], 'run_id': os.environ['GITHUB_RUN_ID'], 'run_attempt': 1})
    try:
        result = subprocess.run([sys.executable, 'scripts/run_ci_workshop_tests.py', sys.executable,
                                 '-m', 'pytest', '-q', '--tb=no', '-p', 'task6_campaign', CASES[config['game']]],
                                cwd=source_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        result = subprocess.CompletedProcess([], 127)
    # Restore only the known logical-case context used by source metadata joins.
    env['PYTEST_CURRENT_TEST'] = CASES[config['game']] + ' (call)'
    try:
        evidence = stage_metadata(config, env, output)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        allowed = {'target_metadata_limit_exceeded', 'target_metadata_unavailable',
                   'artifact_selector_contract_failure'}
        value = error.args[0] if len(error.args) == 1 and isinstance(error.args[0], str) else None
        evidence = value if value in allowed else 'safe_metadata_unavailable'
    write_json(output / 'outcome.json', {'schema_version': 1, 'stream': 'task6-outcome',
               'campaign_id': config['campaign_id'], 'trial_id': config['trial_id'], 'trial': config['trial'],
               'game': config['game'], 'exit_code': result.returncode, 'evidence': evidence,
               'decision': 'stop_for_root_review', 'causal_conclusion': 'unresolved'})
    return execution_status(result.returncode, evidence)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Never print exception text or payloads. No testcase retry here.
        print('Task6 controller stopped before/after its bounded operation', file=sys.stderr)
        sys.exit(2)
