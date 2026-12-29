import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('verification_retention', ROOT/'scripts/prune-verification.py')
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)


class VerificationRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root/'.local/verification'
        self.runs.mkdir(parents=True)
        self.old = time.time() - 96 * 3600

    def run_fixture(self, suffix, report=None, *, offset=0):
        run = self.runs/f'desktop-check-{suffix}'
        (run/'live').mkdir(parents=True)
        (run/'result.json').write_text(json.dumps(report if report is not None else {'passed': True}))
        (run/'live/output.log').write_text('original')
        for path in (run/'result.json', run/'live/output.log', run/'live', run):
            os.utime(path, (self.old + offset, self.old + offset))
        return run

    def git(self, *arguments):
        subprocess.run(['git', *arguments], cwd=self.root, check=True, capture_output=True)

    def test_staged_reference_is_protected_when_worktree_drops_it(self):
        run = self.run_fixture('old12345')
        name = os.fsencode(run.name)
        self.git('init', '--quiet')
        notes = self.root/'notes.md'
        notes.write_text('Original documentation\n')
        self.git('add', '--', 'notes.md')
        self.git('-c', 'user.name=Retention Test', '-c', 'user.email=retention@example.test',
                 '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                 'commit', '--quiet', '-m', 'Add documentation')
        notes.write_text(f'Keep this evidence {run.name}\n')
        self.git('add', '--', 'notes.md')
        notes.write_text('Original documentation\n')
        self.assertIn(name, retention.tracked_references(self.root, {name}))

    def test_pending_report_with_default_false_is_not_terminal(self):
        self.run_fixture('old12345', {'status': 'pending', 'passed': False})
        self.run_fixture('old67890', {'status': None, 'passed': False})
        self.assertEqual(list(retention.runs(self.runs)), [])

    def test_inventory_reports_unrecognized_sizes_without_names_or_deletions(self):
        known = self.run_fixture('valid123')
        self.run_fixture('pending1', {'status': 'pending'})
        (self.run_fixture('missing1')/'result.json').unlink()
        self.run_fixture('other name\nwith spaces')
        (self.runs/'pointer').symlink_to(known)
        mounted = self.run_fixture('mounted1')
        with patch.object(retention, 'mounted_runs', return_value={os.fsencode(mounted.name)}):
            report = retention.inventory(self.runs)
        self.assertTrue(report['partial'])
        self.assertEqual(report['mounted'], 1)
        self.assertEqual(set(report['groups']), {'completed', 'other_name', 'missing_result', 'other_result'})
        for group in report['groups'].values():
            self.assertEqual(group['directories'], 1)
            self.assertGreater(group['allocated_bytes'], 0)
        self.assertNotIn('desktop-check', json.dumps(report))
        self.assertEqual(len(list(self.runs.iterdir())), 6)

    def test_apply_keeps_latest_success_and_failure_for_each_input_path(self):
        expired, retained = [], []
        for passed, suffix in ((True, 'pass'), (False, 'fail')):
            expired.append(self.run_fixture('oldn' + suffix, {'passed': passed, 'input': 'Native XTEST'}))
            expired.append(self.run_fixture('oldr' + suffix, {'passed': passed, 'input': 'RFB'}, offset=1))
            retained.append(self.run_fixture('newn' + suffix, {'passed': passed, 'input_mode': 'native XTEST'}, offset=2))
            retained.append(self.run_fixture('newr' + suffix, {'passed': passed, 'input_mode': 'authenticated RFB'}, offset=3))

        with patch.object(retention, 'tracked_references', return_value=set()), \
                patch.object(retention, 'local_references', return_value=set()), \
                patch.object(retention, 'mounted_runs', return_value=set()), \
                patch.object(retention, 'process_references', return_value=set()):
            report = retention.prune(self.runs, 72, retention.GIB, 500, True)

        self.assertCountEqual(report['artifacts'], [run.name for run in expired])
        self.assertTrue(all(run.is_dir() for run in retained))

    def test_apply_rechecks_nested_writes_after_it_selects_candidates(self):
        active = self.run_fixture('old12345')
        idle = self.run_fixture('old67890', offset=1)
        latest = self.run_fixture('new12345', offset=2)
        call_count = 0

        def process_references(*_args):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                (active/'live/output.log').write_text('continued after review')
            return set()

        with patch.object(retention, 'tracked_references', return_value=set()), \
                patch.object(retention, 'local_references', return_value=set()), \
                patch.object(retention, 'mounted_runs', return_value=set()), \
                patch.object(retention, 'process_references', side_effect=process_references):
            report = retention.prune(self.runs, 72, retention.GIB, 500, True)
        self.assertEqual(report['artifacts'], [idle.name])
        self.assertEqual(report['kept']['changed_during_scan'], 1)
        self.assertEqual((active/'live/output.log').read_text(), 'continued after review')
        self.assertTrue(latest.is_dir())
