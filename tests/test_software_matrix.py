from argparse import ArgumentParser, Namespace
from contextlib import nullcontext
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


class MatrixTests(unittest.TestCase):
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
