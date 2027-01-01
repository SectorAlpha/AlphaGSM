"""GitHub-only helper controls. Synthetic files/fakes; zero live game invocations."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('task6_control_target', HERE / 'task6_campaign.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def configuration(game='asa'):
    return {'schema_version': 1, 'mode': 'execute', 'campaign_id': 'a' * 32,
            'game': game, 'source_sha': 'b' * 40, 'source_tree': 'c' * 40,
            'unit_green_sha': 'b' * 40,
            'job_image': 'ghcr.io/sectoralpha/alphagsm-integration-test@sha256:' + 'd' * 64,
            'job_image_id': 'sha256:' + 'e' * 64,
            'game_image': 'ghcr.io/sectoralpha/alphagsm-' + ('wine-proton' if game == 'asa' else 'steamcmd-linux') + '-runtime@sha256:' + 'f' * 64,
            'game_image_id': 'sha256:' + '1' * 64, 'approved_proof_sha256': '2' * 64,
            'trial': 1, 'trial_id': '3' * 32, 'reserved_parent_sha': '4' * 40,
            'reservations': [{'trial': 1, 'trial_id': '3' * 32}], 'baseline': None}


class ControllerControls(unittest.TestCase):
    def test_reservation_limits_and_repeat_attempts_fail_closed(self):
        with patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '1'}):
            self.assertIs(helper.validate_config(configuration(), execute=True)['baseline'], None)
            for ordinal in (0, 4, True):
                config = configuration()
                config['trial'] = ordinal
                with self.assertRaises(ValueError):
                    helper.validate_config(config, execute=True)
        with patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '2'}):
            with self.assertRaises(ValueError):
                helper.validate_config(configuration(), execute=True)

    def test_missing_instrumentation_cannot_be_workflow_success(self):
        self.assertEqual(helper.execution_status(0, 'safe_metadata_unavailable'), 2)
        self.assertEqual(helper.execution_status(0, 'partial_metadata_stop'), 2)
        self.assertEqual(helper.execution_status(0, 'validated_metadata_requires_root_review'), 0)
        self.assertEqual(helper.execution_status(1, 'validated_metadata_requires_root_review'), 1)
        self.assertEqual(helper.execution_status(-9, 'safe_metadata_unavailable'), 1)

    def test_merge_reservation_parent_is_rejected(self):
        with patch.object(helper, 'command_output', return_value=' '.join(['a' * 40, 'b' * 40, 'c' * 40])):
            with self.assertRaises(ValueError):
                helper.reservation_parent('.')

    def test_later_trial_requires_recorded_baseline_and_reservation_prefix(self):
        config = configuration()
        config.update(trial=2, trial_id='5' * 32)
        config['reservations'].append({'trial': 2, 'trial_id': '5' * 32})
        with patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '1'}):
            with self.assertRaises(ValueError):
                helper.validate_config(config, execute=True)
            config['baseline'] = {'observed': 'baseline-placeholder-for-shape-control'}
            helper.validate_config(config, execute=True)
            config['reservations'][0]['trial_id'] = '5' * 32
            with self.assertRaises(ValueError):
                helper.validate_config(config, execute=True)

    def test_guard_forwards_canonical_actual_start_once_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            server = work / 'server'
            server.mkdir()
            calls, order = [], []
            returned = types.SimpleNamespace(returncode=0, stdout=json.dumps({'dir': str(server), 'map': 'TheIsland_WP', 'adminpassword': 'private-synthetic'}))
            def original(env, *args, **kwargs):
                calls.append((env, args, kwargs))
                order.append(args[1])
                return returned
            state = {'config': configuration(), 'work': work, 'output': work,
                     'root': None, 'starts': 0, 'original': None, 'phases': {}}
            module = types.SimpleNamespace(run_and_assert_ok=original)
            item = types.SimpleNamespace(module=module)
            def gate(env, current):
                self.assertEqual(current['root'], str(server))
                order.append('gate')
            env = {'synthetic': 'unchanged'}
            with patch.object(helper, '_STATE', state), patch.object(helper, 'before_start', gate):
                helper.pytest_runtest_setup(item)
                self.assertIs(module.run_and_assert_ok(env, 'server', 'dump'), returned)
                self.assertIs(module.run_and_assert_ok(env, 'server', 'start', timeout=1200), returned)
                helper.pytest_runtest_teardown(item, None)
            self.assertEqual(order, ['dump', 'gate', 'start'])
            self.assertEqual(calls[-1], (env, ('server', 'start'), {'timeout': 1200}))
            self.assertIs(module.run_and_assert_ok, original)
            self.assertEqual(list(work.iterdir()), [server])

    def test_changed_or_unavailable_build_never_forwards_start(self):
        for changed in (True, False):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                work = Path(temporary)
                root = work / 'server'
                root.mkdir()
                state = {'config': configuration(), 'work': work, 'output': work,
                         'root': root, 'starts': 0}
                state['config']['baseline'] = {'game_appid': 2430930, 'build_id': '1'}
                observed = {'game_appid': 2430930, 'build_id': '2'}
                mocked = patch.object(helper, 'installed_identity', return_value=observed) if changed else patch.object(helper, 'installed_identity', side_effect=ValueError('private-not-output'))
                with mocked, self.assertRaisesRegex(RuntimeError, 'task6_prestart_'):
                    helper.before_start({}, state)
                result = json.loads((work / 'prestart.json').read_text())
                self.assertEqual(result['status'], 'changed' if changed else 'unavailable')
                self.assertNotIn('private-not-output', json.dumps(result))

    def test_exact_canonical_nodes_and_one_subprocess_no_deadline_override(self):
        for game in ('asa', 'ns2'):
            with self.subTest(game=game), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = configuration(game)
                proof = {'synthetic': 'fixed-proof', 'source_sha': config['source_sha']}
                config['approved_proof_sha256'] = hashlib.sha256(helper.canonical(proof)).hexdigest()
                config_path = root / 'trial.json'
                config_path.write_text(json.dumps(config))
                output = root / 'artifact'
                calls = []
                fake_helpers = types.SimpleNamespace(**{name: lambda: None for name in helper.APIS})
                def child(command, **kwargs):
                    self.assertTrue((output / 'invocation.json').exists())
                    calls.append((command, kwargs))
                    return subprocess.CompletedProcess(command, 1)
                environment = {'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': '6' * 40,
                               'GITHUB_RUN_ID': '101', 'ALPHAGSM_WORK_DIR': str(root / 'work'),
                               'PRIVATE_INPUT': 'private-do-not-persist'}
                with patch.dict(os.environ, environment), patch.object(sys, 'argv', ['helper', 'execute', str(config_path), str(root), str(output)]), patch.object(helper, 'source_proof', return_value=proof), patch.object(helper, 'reservation_parent', return_value=config['reserved_parent_sha']), patch.object(helper, 'source_helpers', return_value=fake_helpers), patch.object(helper, 'stage_metadata', return_value='safe_metadata_unavailable'), patch.object(helper.subprocess, 'run', side_effect=child):
                    self.assertEqual(helper.main(), 1)
                self.assertEqual(len(calls), 1)
                command, kwargs = calls[0]
                self.assertEqual(command[-1], helper.CASES[game])
                self.assertEqual(command[1], 'scripts/run_ci_workshop_tests.py')
                self.assertNotIn('timeout', kwargs)
                self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
                self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
                self.assertEqual(kwargs['env']['PYTEST_ADDOPTS'], '')
                self.assertEqual(kwargs['env']['ALPHAGSM_TEST_RUNTIME_BACKEND'], 'docker')
                self.assertNotIn('ALPHAGSM_NS2SERVER_WORKSHOP_COLLECTION', kwargs['env'])
                self.assertNotIn('private-do-not-persist', ''.join(path.read_text() for path in output.iterdir()))

    def test_stage_selects_only_actual_target_and_missing_legacy_validator_stops(self):
        for legacy_supported in (True, False):
            with self.subTest(legacy_supported=legacy_supported), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                output, private = root / 'artifact', root / 'private'
                output.mkdir()
                private.mkdir()
                config = configuration()
                target, readiness = '7' * 32, '8' * 32
                helper.write_json(output / 'prestart.json', {'status': 'observed',
                    'identity': {'build_id': '123'}, 'installed_build': {'build_id': '123'}})
                fixed = []
                for phase in ('readiness_complete', 'status_complete', 'target_query_begin'):
                    path = private / (phase + '.campaign.jsonl')
                    path.write_text(json.dumps({'stream': 'campaign', 'phase': phase,
                        'command_id': target if phase == 'target_query_begin' else None}) + '\n')
                    fixed.append(path)
                build = private / 'build.installed-build.jsonl'
                build.write_text(json.dumps({'stream': 'installed-build'}) + '\n')
                fixed.append(build)
                for identifier, operation in ((target, 'query'), (readiness, 'info')):
                    (private / (identifier + '-a.protocol.jsonl')).write_text(json.dumps({
                        'protocol': 'source_rcon', 'operation': operation, 'command_id': identifier}) + '\n')
                joins = []
                def selector(directory, *, expected):
                    joins.append(dict(expected))
                    if directory == private:
                        return fixed
                    self.assertFalse(any(path.name.startswith(readiness) for path in directory.iterdir()))
                    return [path for path in directory.iterdir()
                            if legacy_supported or not path.name.endswith('.protocol.jsonl')]
                fake = types.SimpleNamespace(_selected_runtime=lambda *_: {'status': 'observed',
                    'game_image_id': config['game_image_id']}, _source_identity=lambda *_: {},
                    metadata_artifact_paths=selector)
                env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(private)}
                with patch.object(helper, 'source_helpers', return_value=fake):
                    result = helper.stage_metadata(config, env, output)
                self.assertEqual(result, 'validated_metadata_requires_root_review' if legacy_supported
                                 else 'target_protocol_unavailable')
                self.assertNotIn('target_command_id', joins[0])
                self.assertEqual(joins[1]['target_command_id'], target)
                self.assertFalse(any(path.name.startswith(readiness) for path in (output / 'validated').iterdir()))

    def test_final_production_asa_reader_with_synthetic_manifest_only(self):
        source = Path(os.environ['TASK6_CONTROL_SOURCE'])
        spec = importlib.util.spec_from_file_location('task6_metadata_controls', source / 'tests/integration_tests/runtime_diagnostics.py')
        diagnostics = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(diagnostics)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'steamapps').mkdir()
            (root / 'steamapps/appmanifest_2430930.acf').write_text('"AppState" { "appid" "2430930" "buildid" "123456" "LastOwner" "private-synthetic" }')
            executable = root / 'ShooterGame/Binaries/Win64/ArkAscendedServer.exe'
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b'not-a-game-fixture')
            result = diagnostics.read_asa_installed_build(root)
            self.assertEqual(result['status'], 'observed')
            self.assertEqual(result['build_id'], '123456')
            self.assertNotIn('private-synthetic', json.dumps(result))

    def test_generated_workflow_shape_is_isolated_and_has_no_recheck(self):
        import yaml
        text = (HERE.parent / 'workflows/task6-live-campaign.yml').read_text()
        document = yaml.safe_load(text)
        trigger = document.get('on', document.get(True))
        self.assertEqual(set(trigger), {'push'})
        self.assertEqual(trigger['push']['paths'], ['.github/task6/trial.json'])
        self.assertEqual(document['permissions'], {'contents': 'read', 'packages': 'read'})
        self.assertEqual(set(document['jobs']), {'prepare', 'campaign', 'verify-publication'})
        self.assertEqual(document['jobs']['campaign']['concurrency']['cancel-in-progress'], False)
        for forbidden in ('workflow_run:', 'workflow_dispatch:', 'run_integration_batch_with_retry',
                          'collect_integration_rechecks', 'ci_game_failure_issues', 'diagnostics/*.json',
                          'results.xml', '--reruns', '--timeout='):
            self.assertNotIn(forbidden, text)
        self.assertIn('github.run_attempt == 1', text)
        self.assertIn('persist-credentials: false', text)
        self.assertIn('validated/*.jsonl', text)


if __name__ == '__main__':
    unittest.main()
