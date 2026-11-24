import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
ENDURANCE = runpy.run_path(str(SCRIPTS / 'verify-endurance.py'))
memory_summary = ENDURANCE['memory_summary']
require_memory_budget = ENDURANCE['require_memory_budget']
audit_report = ENDURANCE['audit_report']


def samples(*totals):
    return [dict(elapsed_seconds=index * 60, pss_kib=total) for index, total in enumerate(totals)]


class EnduranceMemoryTests(unittest.TestCase):
    def test_budget_floor_allows_the_exact_limit(self):
        limit = 128 * 1024
        result = memory_summary(samples(500_000, 500_000 + limit))
        self.assertEqual(result['growth_budget_kib'], limit)
        self.assertEqual(result['budget_status'], 'within_budget')
        require_memory_budget(result)

    def test_larger_initial_total_uses_ten_percent_and_rejects_growth_above_it(self):
        result = memory_summary(samples(2_000_000, 2_200_001))
        self.assertEqual(result['growth_budget_kib'], 200_000)
        self.assertEqual(result['budget_status'], 'over_budget')
        with self.assertRaisesRegex(AssertionError, 'grew by 200001 KiB against a budget of 200000 KiB'):
            require_memory_budget(result)

    def test_incomplete_pss_never_passes_the_required_budget(self):
        for totals in ((), (500_000,), (500_000, None, 501_000)):
            with self.subTest(totals=totals):
                result = memory_summary(samples(*totals))
                self.assertEqual(result['samples_with_total_pss'], sum(value is not None for value in totals))
                self.assertEqual(result['budget_status'], 'insufficient_samples')
                self.assertNotIn('within_growth_budget', result)
                with self.assertRaisesRegex(AssertionError, 'do not establish complete session PSS'):
                    require_memory_budget(result)

    def test_window_medians_ignore_individual_transient_peaks(self):
        totals = (400_000, 450_000, 800_000, 440_000, 445_000, 455_000, 452_000, 1_200_000, 448_000, 451_000)
        result = memory_summary(samples(*totals))
        self.assertEqual(result['median_window_samples'], 5)
        self.assertEqual(result['initial_kib'], 445_000)
        self.assertEqual(result['final_kib'], 452_000)
        self.assertEqual(result['growth_kib'], 7_000)
        require_memory_budget(result)


class EnduranceAuditTests(unittest.TestCase):
    def write_report(self, *, elapsed=120, mode='rfb', totals=(650_000, 651_000)):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.report = dict(status='finished', input=mode, warmup_cycles=1, requested_seconds=elapsed,
                           elapsed_seconds=elapsed + .003, steady_cycles=len(totals), session_status='stopped',
                           session_failure=None, installed_bundle={'sealed_after_run': True})
        self.records = [dict(cycle=1, phase='warmup', input=mode, transfers=ENDURANCE['TRANSFERS'])]
        roles = ['session', 'compositor', 'shell', 'dbus', 'xwayland', 'gtk', 'demo', 'chromium', 'x11', 'xvfb']
        if mode == 'rfb':
            roles.extend(('exporter', 'gateway'))
        for index, total in enumerate(totals, 1):
            row = dict(self.records[0], cycle=index + 1, phase='steady', elapsed_seconds=index * 60,
                       roots={role: {'start_ticks': tick} for tick, role in enumerate(roles, 10)},
                       pss_kib=total, pss_unreadable_pids=[256] if total is None else [])
            self.records.append(row)

    def audit(self, trailing=''):
        (self.directory/'result.json').write_text(json.dumps(self.report))
        (self.directory/'samples.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in self.records) + trailing)
        return audit_report(self.directory)

    def test_replays_the_full_legacy_rfb_report_without_a_memory_summary(self):
        elapsed = ENDURANCE['ENDURANCE_SECONDS']
        self.write_report(elapsed=elapsed, totals=(650_000,) * (elapsed // 60))
        audit = self.audit()
        self.assertEqual(audit['status'], 'duration_met')
        self.assertEqual(audit['first_sampled_seconds'], 60)
        self.assertEqual(audit['sampled_seconds'], elapsed)
        self.assertEqual(audit['max_sample_interval_seconds'], 60)
        self.assertTrue(all(audit['checks'].values()))

    def test_reported_duration_cannot_extend_a_short_sample_log(self):
        self.write_report()
        required = ENDURANCE['ENDURANCE_SECONDS']
        self.report.update(requested_seconds=required, elapsed_seconds=required)
        audit = self.audit()
        self.assertEqual(audit['status'], 'failed')
        self.assertEqual(audit['sampled_seconds'], 120)
        self.assertTrue(audit['checks']['completed_workload'])
        self.assertTrue(audit['checks']['sample_sequence'])
        self.assertFalse(audit['checks']['sampled_duration'])

    def test_short_run_and_running_report_never_satisfy_full_duration(self):
        self.write_report(mode='native')
        del self.report['installed_bundle']
        audit = self.audit()
        self.assertEqual(audit['status'], 'short_run')
        self.assertNotIn('sealed_installation', audit['checks'])
        self.report['status'] = 'running'
        audit = self.audit(trailing='{"cycle":')
        self.assertEqual(audit['status'], 'running')
        self.assertTrue(audit['trailing_partial_record'])
        self.assertEqual(audit['steady_cycles'], 2)
        self.report['status'] = 'finished'
        with self.assertRaisesRegex(ValueError, 'incomplete record'):
            self.audit(trailing='{"cycle":')

    def test_finished_driver_result_still_fails_on_missing_or_excessive_pss(self):
        for totals, status in (((650_000, None), 'insufficient_samples'), ((650_000, 900_000), 'over_budget')):
            with self.subTest(totals=totals):
                self.write_report(totals=totals)
                self.report['memory'] = {'budget_status': 'within_budget'}
                audit = self.audit()
                self.assertEqual(audit['status'], 'failed')
                self.assertEqual(audit['memory']['budget_status'], status)
                self.assertFalse(audit['checks']['growth_budget'])

    def test_duplicate_or_incomplete_cycles_do_not_establish_the_workload(self):
        self.write_report()
        self.records[-1]['cycle'] -= 1
        with self.assertRaisesRegex(ValueError, 'sequence'):
            self.audit()
        self.records.pop()
        self.assertFalse(self.audit()['checks']['sample_sequence'])

    def test_replaced_session_root_or_unclean_shutdown_cannot_pass(self):
        self.write_report()
        self.records[-1]['roots']['shell']['start_ticks'] += 1
        with self.assertRaisesRegex(ValueError, 'changed a session root identity'):
            self.audit()
        self.records[-1]['roots']['shell']['start_ticks'] -= 1
        self.report['session_failure'] = {'component': 'shell'}
        self.report['installed_bundle']['sealed_after_run'] = False
        checks = self.audit()['checks']
        self.assertFalse(checks['clean_shutdown'])
        self.assertFalse(checks['sealed_installation'])
