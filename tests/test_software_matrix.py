from argparse import ArgumentParser, Namespace
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
import software_matrix
from validation import source_digests, verification_path, verification_root


class MatrixTests(unittest.TestCase):
    def test_verifier_and_product_are_hashed_from_separate_trees(self):
        with TemporaryDirectory() as directory:
            checkout, bundle = Path(directory), Path(directory)/'bundle'
            bundle.mkdir()
            (checkout/'driver').write_bytes(b'test')
            (checkout/'runtime').write_bytes(b'new code')
            (bundle/'runtime').write_bytes(b'installed')
            result = source_digests(checkout, bundle, drivers=['driver'], runtime=['runtime'])
            self.assertEqual(result['driver'], hashlib.sha256(b'test').hexdigest())
            self.assertEqual(result['runtime'], hashlib.sha256(b'installed').hexdigest())
            with self.assertRaises(ValueError):
                source_digests(checkout, bundle, drivers=['runtime'], runtime=['runtime'])
            (bundle/'runtime').unlink()
            with self.assertRaises(FileNotFoundError):
                source_digests(checkout, bundle, drivers=['driver'], runtime=['runtime'])

    def test_shared_run_parent_preserves_fixture_links(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shared = root/'shared'
            (shared/'verification').mkdir(parents=True)
            (root/'.local').symlink_to(shared)
            base = verification_root(root)
            self.assertEqual(base, (shared/'verification').resolve())
            fixture = base/'fixture'
            fixture.symlink_to(shared)
            self.assertTrue(fixture.is_symlink())
            self.assertNotEqual(fixture.as_uri(), fixture.resolve().as_uri())
            self.assertEqual(verification_path(root, fixture), '.local/verification/fixture')
            self.assertEqual(root/verification_path(root, fixture), root/'.local/verification/fixture')
            with self.assertRaises(ValueError):
                verification_path(root, shared/'unrelated')

    def test_release_provenance_uses_installed_modules_and_local_drivers(self):
        sources = runpy.run_path(str(SCRIPTS/'verify-application-recovery.py'))['sources']
        driver = 'scripts/verify-file-drag.py'
        checkout = sources(checks=[driver])
        with TemporaryDirectory() as directory:
            product = Path(directory)
            for name in checkout:
                if name.endswith('.rs'):
                    continue
                path = product/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'old release')
            old = 'crates/luma-compositor/src/retired/module.rs'
            (product/old).parent.mkdir(parents=True)
            (product/old).write_bytes(b'old module')
            report = sources(product, checks=[driver])
            self.assertEqual([name for name in report if name.endswith('.rs')], [old])
            self.assertEqual(report[old], hashlib.sha256(b'old module').hexdigest())
            self.assertEqual(report['files/main.py'], hashlib.sha256(b'old release').hexdigest())
            self.assertEqual(report[driver], checkout[driver])
            (product/'files/main.py').unlink()
            with self.assertRaises(FileNotFoundError):
                sources(product)

    def run_m1(self, selected=(), *, jobs=None):
        with TemporaryDirectory() as directory, patch('releasectl.Releases') as releases:
            root = Path(directory)
            manifest = {'remote': {}, 'terminal': {}, 'ime': {}}
            store = releases.return_value
            store.store = root
            store.use_bundle.return_value = nullcontext((None, root, manifest, None))
            store.validate.return_value = root, manifest
            argv = ['verify-m1-software.py', '--installed-bundle', directory, 'fixture',
                    '--report', str(root/'report'), '--interaction-regressions', '--xwayland-drag-regressions']
            for option in ('chromium-executable', 'electron-executable', 'firefox-executable', 'gesture-host'):
                argv.extend(['--'+option, sys.executable])
            for name in selected:
                argv.extend(['--case', name])
            if jobs is not None:
                argv.extend(['--jobs', str(jobs)])
            batches = []

            def run(report, bundle, lane):
                batches.append([name for name, _, _ in lane])
                return [dict(case=name, exit_code=int(name == 'rfb-recovery')) for name, _, _ in lane]

            with patch.object(sys, 'argv', argv), patch('validation.run_bundle_cases', run), \
                    patch.object(software_matrix, 'run_bundle_cases', run):
                main = runpy.run_path(str(SCRIPTS/argv[0]))['main']
                code = main()
            result = json.loads((root/'report/result.json').read_text())
            self.assertEqual(code == 0, result['passed'])
            return batches, result

    def test_m1_recovery_runs_separately_and_failure_is_reported(self):
        batches, result = self.run_m1()
        self.assertEqual(batches[-1], ['native-recovery', 'native-dock-recovery',
                                      'rfb-recovery', 'rfb-dock-recovery'])
        self.assertEqual(len({case['case'] for case in result['cases']}), 34)
        self.assertEqual(len(result['cases']), 34)
        self.assertEqual(result['parallel_lanes'], 3)
        self.assertTrue(result['complete_matrix'])
        self.assertFalse(result['passed'])

    def test_m1_filtered_runs_allow_either_phase_to_be_empty(self):
        for case in ('native-recovery', 'rfb-window-state'):
            batches, result = self.run_m1([case])
            self.assertEqual(batches, [[case]])
            self.assertEqual(result['parallel_lanes'], int(case != 'native-recovery'))
            self.assertFalse(result['complete_matrix'])
            self.assertTrue(result['passed'])

    def test_m1_single_worker_preserves_case_order_and_recovery(self):
        batches, result = self.run_m1(jobs=1)
        self.assertEqual(result['parallel_lanes'], 1)
        self.assertEqual(len(batches), 4)
        self.assertEqual([name for batch in batches for name in batch], [case['case'] for case in result['cases']])
        self.assertTrue(all(name.endswith('-recovery') for name in batches[-1]))

    def test_m4_separates_functional_checks_from_latency(self):
        with TemporaryDirectory() as directory, patch('releasectl.Releases') as releases:
            root = Path(directory)
            manifest = {'remote': {'headless_capture_sha256': 'fixture'}}
            store = releases.return_value
            store.store = root
            store.use_bundle.return_value = nullcontext((None, root, manifest, None))
            store.validate.return_value = root, manifest
            argv = ['verify-m4-software.py', '--installed-bundle', directory, 'fixture', '--jobs', '1',
                    '--report', str(root/'report'), '--firefox-executable', sys.executable,
                    '--case', 'chromium-display', '--case', 'chromium-network', '--case', 'latency']
            phases = []

            def run(report, bundle, lane):
                phases.extend(name for name, _, _ in lane)
                return [dict(case=name, exit_code=0) for name, _, _ in lane]

            def measure(*args):
                phases.append('latency')
                return []

            with patch.object(sys, 'argv', argv), patch.object(software_matrix, 'run_bundle_cases', run):
                main = runpy.run_path(str(SCRIPTS/argv[0]))['main']
                with patch.dict(main.__globals__, measure_links=measure):
                    self.assertEqual(main(), 0)
            self.assertEqual(phases, ['chromium-display', 'chromium-network', 'latency'])
            result = json.loads((root/'report/result.json').read_text())
            self.assertEqual(result['parallel_lanes'], 1)
            self.assertFalse(result['complete_software_matrix'])

    def test_all_verifiers_exist_and_names_are_unique(self):
        for milestone, size in [('m3', 43), ('m5', 19)]:
            lanes = runpy.run_path(str(SCRIPTS/f'verify-{milestone}-software.py'))['case_lanes']()
            cases = [case for lane in lanes for case in lane]
            self.assertEqual(len(cases), size)
            self.assertEqual(len({case[0] for case in cases}), size)
            for _, verifier, _ in cases:
                self.assertTrue((SCRIPTS/verifier).is_file())

    def run_fixture(self, selected=None, *, changed=False, failed=False):
        with TemporaryDirectory() as directory, patch.object(software_matrix, 'Releases') as releases:
            root = Path(directory)
            args = Namespace(case=selected, jobs=1, installed_bundle=(directory, 'fixture'), report=root/'report')
            manifest = {'remote': {}}
            store = releases.return_value
            store.store = root
            store.use_bundle.return_value = nullcontext((None, root, manifest, None))
            store.validate.return_value = root, {} if changed else manifest
            lanes = [[('native', 'example.py', ())], [('rfb', 'example.py', ('--remote-input',))]]

            def run(report, bundle, lane):
                self.assertEqual(bundle, ('--installed-bundle', directory, 'fixture'))
                return [dict(case=name, exit_code=int(failed)) for name, _, _ in lane]

            with patch.object(software_matrix, 'run_bundle_cases', run):
                code = software_matrix.run_matrix('M5', __file__, ArgumentParser(), args, lanes)
            result = json.loads((args.report/'result.json').read_text())
            self.assertEqual(code == 0, result['passed'])
            return result

    def test_filtered_rerun_is_never_a_complete_pass(self):
        result = self.run_fixture(['rfb'])
        self.assertTrue(result['passed'])
        self.assertFalse(result['complete_matrix'])
        self.assertEqual([case['case'] for case in result['cases']], ['rfb'])

    def test_changed_bundle_or_failed_case_fails_matrix(self):
        self.assertTrue(self.run_fixture()['passed'])
        self.assertFalse(self.run_fixture(changed=True)['passed'])
        self.assertFalse(self.run_fixture(failed=True)['passed'])
