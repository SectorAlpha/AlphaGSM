"""Tests-only publication regressions. No game or production validator is invoked.

Root runs these remotely before any workflow/publication implementation change.
The future publication module reads only synthetic allowlisted files in these
tests. Its absence is an intended assertion failure rather than an import error.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
FIXED = ('source-proof.json', 'invocation.json', 'prestart.json',
         'pytest-phases.json', 'outcome.json')
VALIDATED = ('validated/one.campaign.jsonl', 'validated/two.protocol.jsonl')
BASE = '${{ steps.artifact_paths.outputs.artifact_dir }}'
UPLOAD_NAME = 'task6-metadata-${{ github.run_id }}-attempt1-${{ needs.prepare.outputs.game }}'


def synthetic_file(root, relative):
    """Fixed unit-local bytes, explicitly not production metadata/attestation."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps({'synthetic_publication_control': True, 'name': relative},
                                sort_keys=True) + '\n').encode('ascii'))
    return path


def inventory(root, names, *, mode='execute', helper_outcome='success'):
    """Independent expected names/hashes; never copies actual file contents."""
    return {'schema_version': 1, 'mode': mode, 'helper_outcome': helper_outcome,
            'files': [{'path': name, 'sha256': hashlib.sha256((root / name).read_bytes()).hexdigest()}
                      for name in sorted(names)]}


class PublicationWorkflowContract(unittest.TestCase):
    def workflow(self):
        import yaml
        return yaml.safe_load((HERE.parent / 'workflows/task6-live-campaign.yml').read_text())

    def upload(self, document):
        matches = [step for step in document['jobs']['campaign']['steps']
                   if step.get('uses', '').startswith('actions/upload-artifact@')]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_multiline_upload_never_uses_host_runner_temp_prefix(self):
        upload = self.upload(self.workflow())
        self.assertNotIn('${{ runner.temp }}', upload['with']['path'],
                         'one multiline INPUT_PATH receives only one host-prefix translation')
        self.assertEqual(upload['with']['path'].strip().splitlines(),
                         [BASE + '/' + name for name in (*FIXED, 'validated/*.jsonl')],
                         'all six existing allowlisted entries must share the container-derived output')
        self.assertEqual(upload['with']['name'], UPLOAD_NAME)
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertFalse(upload['with']['overwrite'])

    def test_artifact_directory_output_is_derived_from_shell_runner_temp(self):
        steps = self.workflow()['jobs']['campaign']['steps']
        paths = [step for step in steps if step.get('id') == 'artifact_paths']
        self.assertEqual(len(paths), 1,
                         'the shell must emit its translated artifact directory once')
        self.assertEqual(paths[0].get('shell'), 'bash')
        script = paths[0].get('run', '')
        self.assertIn('artifact_dir="$RUNNER_TEMP/task6-output/artifact"', script)
        self.assertIn("printf 'artifact_dir=%s\\n' \"$artifact_dir\"", script)
        self.assertIn('>> "$GITHUB_OUTPUT"', script)
        self.assertLess(steps.index(paths[0]), steps.index(self.upload(self.workflow())))

    def test_publication_manifest_is_bounded_handoff_and_preserves_helper_failure(self):
        campaign = self.workflow()['jobs']['campaign']
        steps = campaign['steps']
        case = [step for step in steps if step.get('id') == 'case']
        self.assertEqual(len(case), 1, 'the actual helper step needs a stable outcome reference')
        self.assertNotEqual(case[0].get('continue-on-error'), True)
        self.assertNotIn('always()', str(case[0].get('if', '')),
                         'a failed publication-code hash guard must block any future case')
        self.assertIn('task6_campaign.py', case[0].get('run', ''))
        manifest = [step for step in steps if step.get('id') == 'publication_manifest']
        self.assertEqual(len(manifest), 1, 'capture only relative allowlisted names and SHA-256')
        self.assertIn('always()', str(manifest[0].get('if', '')))
        script = manifest[0].get('run', '')
        self.assertIn('task6_publication.py build', script)
        self.assertIn('build "$TASK6_ARTIFACT_DIR"', script)
        self.assertIn('--mode "$TASK6_MODE"', script)
        self.assertIn("--helper-outcome '${{ steps.case.outcome }}'", script)
        self.assertIn('--github-output "$GITHUB_OUTPUT"', script)
        self.assertEqual(manifest[0].get('env', {}).get('TASK6_ARTIFACT_DIR'), BASE)
        self.assertEqual(campaign.get('outputs', {}).get('publication_manifest'),
                         '${{ steps.publication_manifest.outputs.manifest }}')
        self.assertLess(steps.index(manifest[0]), steps.index(self.upload(self.workflow())))

    def test_independent_host_job_downloads_and_verifies_exact_manifest(self):
        document = self.workflow()
        self.assertIn('verify-publication', document['jobs'],
                      'upload success with one file cannot establish publication completeness')
        verify = document['jobs']['verify-publication']
        self.assertEqual(set(verify['needs']), {'prepare', 'campaign'})
        self.assertEqual(verify['runs-on'], 'ubuntu-24.04')
        self.assertNotIn('container', verify)
        self.assertIn('always()', str(verify.get('if', '')))
        self.assertIn("needs.prepare.outputs.enabled == 'true'", str(verify.get('if', '')))
        downloads = [step for step in verify['steps']
                     if step.get('uses', '').startswith('actions/download-artifact@')]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]['with']['name'], UPLOAD_NAME)
        self.assertEqual(downloads[0]['with']['path'], '${{ runner.temp }}/task6-publication-check')
        validators = [step for step in verify['steps']
                      if 'task6_publication.py verify' in step.get('run', '')]
        self.assertEqual(len(validators), 1)
        self.assertNotIn('always()', str(validators[0].get('if', '')),
                         'download or hash-guard failure must block verification code execution')
        self.assertEqual(validators[0].get('env', {}).get('TASK6_PUBLICATION_MANIFEST'),
                         '${{ needs.campaign.outputs.publication_manifest }}')
        self.assertIn('--manifest-env TASK6_PUBLICATION_MANIFEST', validators[0]['run'])
        self.assertIn('"$RUNNER_TEMP/task6-publication-check"', validators[0]['run'])
        for step in verify['steps']:
            self.assertNotEqual(step.get('continue-on-error'), True)

    def test_new_publication_module_hash_is_bound_before_case_upload_and_verify(self):
        document = self.workflow()
        self.assertRegex(document.get('env', {}).get('TASK6_PUBLICATION_SHA256', ''),
                         r'\A[a-f0-9]{64}\Z',
                         'the workflow-hashed literal must bind the future standalone module')
        for name in ('campaign', 'verify-publication'):
            self.assertIn(name, document['jobs'])
            self.assertNotIn('TASK6_PUBLICATION_SHA256', document['jobs'][name].get('env', {}))
        campaign = document['jobs']['campaign']['steps']
        verifier = document['jobs']['verify-publication']['steps']
        for steps, identifier, before in ((campaign, 'publication_guard', 'case'),
                                           (campaign, 'publication_recheck', 'publication_manifest'),
                                           (verifier, 'publication_verify_guard', None)):
            guards = [step for step in steps if step.get('id') == identifier]
            self.assertEqual(len(guards), 1, 'each code-execution boundary needs an inline hash guard')
            script = guards[0].get('run', '')
            self.assertIn('hashlib.sha256', script)
            self.assertIn('TASK6_PUBLICATION_SHA256', script)
            self.assertIn('task6_publication.py', script)
            self.assertIn('raise SystemExit(2)', script)
            self.assertNotEqual(guards[0].get('continue-on-error'), True)
            if before is not None:
                targets = [step for step in steps if step.get('id') == before]
            else:
                targets = [step for step in steps if 'task6_publication.py verify' in step.get('run', '')]
            self.assertEqual(len(targets), 1)
            self.assertLess(steps.index(guards[0]), steps.index(targets[0]))
        manifest = next(step for step in campaign if step.get('id') == 'publication_manifest')
        self.assertIn("steps.publication_recheck.outcome == 'success'", str(manifest.get('if', '')))
        self.assertIn("steps.publication_recheck.outcome == 'success'", str(self.upload(document).get('if', '')))
        self.assertEqual(str(self.upload(document).get('if', '')).strip(),
                         "always() && steps.publication_recheck.outcome == 'success' "
                         "&& steps.publication_manifest.outcome == 'success'",
                         'manifest rejection must block upload, including rejected oversized fixed files')


class PublicationInventoryContract(unittest.TestCase):
    def subject(self):
        path = HERE / 'task6_publication.py'
        self.assertTrue(path.is_file(),
                        'missing bounded publication verifier; one-file uploads currently go green')
        spec = importlib.util.spec_from_file_location('task6_publication_subject', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def complete(self, root):
        for name in (*FIXED, *VALIDATED):
            synthetic_file(root, name)
        return inventory(root, (*FIXED, *VALIDATED))

    def test_complete_execute_manifest_contains_only_sorted_names_and_hashes(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            expected = self.complete(root)
            synthetic_file(root, 'doctor-private.json')
            synthetic_file(root, 'private-metadata/private.json')
            actual = subject.build_manifest(root, mode='execute', helper_outcome='success')
            self.assertEqual(actual, expected)
            self.assertNotIn('synthetic_publication_control', json.dumps(actual))
            (root / 'doctor-private.json').unlink()
            (root / 'private-metadata/private.json').unlink()
            (root / 'private-metadata').rmdir()
            self.assertIs(subject.verify_publication(root, actual), True)

    def test_one_source_proof_is_sufficient_only_in_successful_proof_mode(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_file(root, FIXED[0])
            expected = inventory(root, [FIXED[0]], mode='proof')
            self.assertEqual(subject.build_manifest(root, mode='proof', helper_outcome='success'), expected)
            self.assertIs(subject.verify_publication(root, expected), True)
            # These paths are outside all six upload patterns and must remain ignored.
            synthetic_file(root, 'doctor-private.json')
            synthetic_file(root, 'private-metadata/private.json')
            self.assertEqual(subject.build_manifest(root, mode='proof', helper_outcome='success'), expected)

    def test_proof_mode_rejects_execute_only_fixed_file_selected_by_upload(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_file(root, 'source-proof.json')
            synthetic_file(root, 'outcome.json')
            with self.assertRaises(ValueError):
                subject.build_manifest(root, mode='proof', helper_outcome='success')

    def test_proof_mode_rejects_validated_jsonl_selected_by_upload(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_file(root, 'source-proof.json')
            synthetic_file(root, 'validated/one.campaign.jsonl')
            with self.assertRaises(ValueError):
                subject.build_manifest(root, mode='proof', helper_outcome='success')

    def test_successful_execute_cannot_build_manifest_from_source_proof_only(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_file(root, FIXED[0])
            with self.assertRaises(ValueError):
                subject.build_manifest(root, mode='execute', helper_outcome='success')

    def test_verifier_independently_rejects_forged_complete_claim_for_one_file(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_file(root, FIXED[0])
            incomplete = inventory(root, [FIXED[0]], mode='execute')
            with self.assertRaises(ValueError):
                subject.verify_publication(root, incomplete)

    def test_failed_execute_partial_can_be_inventoried_but_never_verifies_as_success(self):
        subject = self.subject()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_file(root, FIXED[0])
            expected = inventory(root, [FIXED[0]], helper_outcome='failure')
            self.assertEqual(subject.build_manifest(root, mode='execute', helper_outcome='failure'), expected)
            with self.assertRaises(ValueError):
                subject.verify_publication(root, expected)

    def test_missing_or_changed_downloaded_file_is_rejected(self):
        subject = self.subject()
        for kind in ('missing', 'changed'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                expected = self.complete(root)
                target = root / 'outcome.json'
                if kind == 'missing':
                    target.unlink()
                else:
                    target.write_bytes(b'{"synthetic_changed":true}\n')
                with self.assertRaises(ValueError):
                    subject.verify_publication(root, expected)

    def test_unknown_downloaded_file_and_container_prefix_nesting_are_rejected(self):
        subject = self.subject()
        for extra in ('doctor-private.json', '__w/_temp/task6-output/artifact/source-proof.json'):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                expected = self.complete(root)
                synthetic_file(root, extra)
                with self.assertRaises(ValueError):
                    subject.verify_publication(root, expected)

    def test_manifest_rejects_traversal_duplicates_and_symlink_inputs(self):
        subject = self.subject()
        for kind in ('traversal', 'duplicate', 'symlink'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                expected = self.complete(root)
                if kind == 'traversal':
                    expected['files'][0]['path'] = '../outside.json'
                elif kind == 'duplicate':
                    expected['files'].append(dict(expected['files'][0]))
                else:
                    target = root / 'outcome.json'
                    target.unlink()
                    target.symlink_to(root / 'source-proof.json')
                with self.assertRaises(ValueError):
                    subject.verify_publication(root, expected)

    def test_inventory_accepts_197_files_and_rejects_oversized_or_overbound_files(self):
        subject = self.subject()
        for kind in ('oversized', 'file_count', 'source_limit'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.complete(root)
                if kind == 'oversized':
                    (root / 'outcome.json').write_bytes(b'x' * 65537)
                else:
                    # Existing two validated files plus190 reaches the source-valid192;
                    # plus191 exceeds it by one (198 total rather than197).
                    for index in range(190 if kind == 'source_limit' else 191):
                        synthetic_file(root, 'validated/bounded-%03d.campaign.jsonl' % index)
                if kind == 'source_limit':
                    actual = subject.build_manifest(root, mode='execute', helper_outcome='success')
                    self.assertEqual(len(actual['files']), 197)
                    self.assertIs(subject.verify_publication(root, actual), True)
                else:
                    with self.assertRaises(ValueError):
                        subject.build_manifest(root, mode='execute', helper_outcome='success')


if __name__ == '__main__':
    unittest.main()
