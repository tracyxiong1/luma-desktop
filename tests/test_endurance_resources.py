import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
ENDURANCE = runpy.run_path(str(SCRIPTS / 'verify-endurance.py'))
memory_summary = ENDURANCE['memory_summary']
require_memory_budget = ENDURANCE['require_memory_budget']
audit_report = ENDURANCE['audit_report']


def samples(*totals):
    return [dict(elapsed_seconds=index * 60, pss_kib=total) for index, total in enumerate(totals)]


class EnduranceMemoryTests(unittest.TestCase):
    def test_phase_growth_pairs_only_complete_adjacent_root_readings(self):
        def reading(before, after):
            return dict(roots=dict(shell=dict(before_input_anon_kib=before, pss_anon_kib=after),
                                   legacy=dict(pss_anon_kib=100)))

        rows = [reading(1, 10), reading(6, 14), reading(None, 3), reading(5, 0)]
        self.assertEqual(ENDURANCE['phase_growth'](rows),
                         dict(shell=dict(intervals=2, idle_kib=-2, workload_kib=3)))
        self.assertEqual(ENDURANCE['phase_growth'](rows[:1]), {})

    def test_component_totals_charge_browser_children_once_and_keep_missing_values(self):
        tree = {
            10: dict(parent_pid=1, pss_kib=12, pss_anon_kib=4),
            11: dict(parent_pid=10, pss_kib=20, pss_anon_kib=12),
            12: dict(parent_pid=11, pss_kib=30, pss_anon_kib=16),
            13: dict(parent_pid=12, pss_kib=50, pss_anon_kib=20),
            14: dict(parent_pid=10, pss_kib=7),
        }
        roots = dict(session=10, chromium=11)
        totals = ENDURANCE['component_memory'](tree, roots)
        self.assertEqual(totals['chromium'], dict(processes=3, pss_kib=100, pss_anon_kib=48))
        self.assertEqual(totals['session'], dict(processes=2, pss_kib=19, pss_anon_kib=None))
        tree[13]['pss_kib'] = None
        self.assertIsNone(ENDURANCE['component_memory'](tree, roots)['chromium']['pss_kib'])
        tree[12]['parent_pid'] = 13
        with self.assertRaises(ValueError):
            ENDURANCE['component_memory'](tree, roots)

    def test_component_growth_uses_complete_series_and_ignores_single_peaks(self):
        rows = [dict(roots={'shell': {}}, components={'shell': dict(pss_kib=value, pss_anon_kib=anon)})
                for value, anon in [(10, 2), (10, 2), (100, 2), (20, None), (20, 5), (200, 5)]]
        self.assertEqual(ENDURANCE['component_growth'](rows), {'shell': dict(pss_kib=10, pss_anon_kib=None)})
        self.assertIsNone(ENDURANCE['component_growth'](rows[:1]))
        del rows[0]['components']
        self.assertIsNone(ENDURANCE['component_growth'](rows))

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

    def use_running_driver(self, pid):
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        self.report.update(status='running', driver_pid=pid, driver_start_ticks=int(stat[19]),
                           host_boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())

    def test_replays_the_full_legacy_rfb_report_without_a_memory_summary(self):
        elapsed = ENDURANCE['ENDURANCE_SECONDS']
        self.write_report(elapsed=elapsed, totals=(650_000,) * (elapsed // 60))
        audit = self.audit()
        self.assertEqual(audit['status'], 'duration_met')
        self.assertIsNone(audit['component_growth'])
        self.assertEqual(audit['first_sampled_seconds'], 60)
        self.assertEqual(audit['sampled_seconds'], elapsed)
        self.assertEqual(audit['max_sample_interval_seconds'], 60)
        self.assertEqual(audit['memory_trends']['rising_roles'], [])
        self.assertIsNone(audit['memory_trends']['windows'][0]['root_medians_kib']['x11'])
        self.assertEqual(audit['memory_trends']['rising_anon_roles'], [])
        self.assertIsNone(audit['memory_trends']['windows'][0]['root_anon_medians_kib']['x11'])
        self.assertTrue(all(audit['checks'].values()))

    def test_audit_splits_idle_and_workload_changes_without_changing_budget(self):
        self.write_report(mode='native')
        baseline = self.audit()
        self.assertEqual(baseline['phase_growth'], {})
        for i, row in enumerate(self.records[1:]):
            row['roots']['shell'].update(before_input_anon_kib=i + 4, pss_anon_kib=i + 6)
        audit = self.audit()
        intervals = len(self.records) - 2
        self.assertEqual(audit['phase_growth']['shell'],
                         dict(intervals=intervals, idle_kib=-intervals, workload_kib=2 * intervals))
        self.assertEqual(audit['memory'], baseline['memory'])

    def test_audit_checks_component_rollup_against_whole_session(self):
        self.write_report(mode='native')
        for row in self.records[1:]:
            row['process_count'] = len(row['roots'])
            row['components'] = {role: dict(processes=1, pss_kib=row['pss_kib'] // len(row['roots']),
                                             pss_anon_kib=100) for role in row['roots']}
        self.assertEqual(self.audit()['component_growth']['chromium'], dict(pss_kib=100, pss_anon_kib=0))
        self.records[-1]['components']['chromium']['pss_kib'] += 1
        with self.assertRaisesRegex(ValueError, 'inconsistent component totals'):
            self.audit()

    def test_audit_exposes_a_rising_root_under_a_flat_session_total(self):
        window = 6 * 3600
        self.write_report(elapsed=3 * window, totals=(650_000,) * 7)
        for i, row in enumerate(self.records[1:]):
            row['elapsed_seconds'] = i * window // 2
            row['roots']['x11']['pss_kib'] = 10_000 + 500 * i
            row['roots']['chromium']['pss_kib'] = 80_000 - 500 * i
        audit = self.audit()
        self.assertTrue(audit['checks']['growth_budget'])
        trends = audit['memory_trends']
        self.assertEqual(trends['rising_roles'], ['x11'])
        self.assertEqual([w['total_median_kib'] for w in trends['windows']], [650_000] * 3)
        self.assertEqual([w['root_medians_kib']['x11'] for w in trends['windows']], [10_250, 11_250, 12_250])
        self.records[3]['roots']['x11']['pss_kib'] = None
        self.assertEqual(self.audit()['memory_trends']['rising_roles'], [])

    def test_anonymous_total_uses_complete_component_groups_including_children(self):
        window = 6 * 3600
        self.write_report(elapsed=3 * window, mode='native', totals=(650_000,) * 7)
        for i, row in enumerate(self.records[1:]):
            row.update(elapsed_seconds=i * window // 2, process_count=len(row['roots']) + 1)
            row['roots']['chromium']['pss_anon_kib'] = 1
            row['components'] = {role: dict(processes=1, pss_kib=65_000, pss_anon_kib=0)
                                 for role in row['roots']}
            row['components']['chromium'].update(processes=2, pss_anon_kib=1 + 100 * i)
        audit = self.audit()
        trends = audit['memory_trends']
        self.assertTrue(audit['checks']['growth_budget'])
        self.assertEqual(audit['memory']['growth_kib'], 0)
        self.assertEqual(audit['anonymous_memory']['growth_kib'], 400)
        self.assertEqual([w['total_anon_median_kib'] for w in trends['windows']], [51, 251, 451])
        self.assertIs(trends['rising_total_anon'], True)
        self.assertEqual(trends['rising_anon_roles'], [])
        self.records[3]['components']['chromium']['pss_anon_kib'] = 65_001
        with self.assertRaisesRegex(ValueError, 'exceeds component PSS'):
            self.audit()
        self.records[3]['components']['chromium']['pss_anon_kib'] = None
        self.records[3]['pss_anon_kib'] = 201
        missing = self.audit()
        self.assertEqual(missing['anonymous_memory']['budget_status'], 'insufficient_samples')
        self.assertIsNone(missing['memory_trends']['windows'][1]['total_anon_median_kib'])
        self.assertIsNone(missing['memory_trends']['rising_total_anon'])
        self.assertEqual(missing['checks'], audit['checks'])

    def test_audit_tracks_anonymous_pss_when_total_pss_is_flat(self):
        window = 6 * 3600
        self.write_report(elapsed=3 * window, totals=(650_000,) * 7)
        for i, row in enumerate(self.records[1:]):
            row['elapsed_seconds'] = i * window // 2
            row['roots']['x11'].update(pss_kib=10_000, pss_anon_kib=500 * i)
            row['roots']['gtk'].update(pss_kib=15_000, pss_anon_kib=0)
        trends = self.audit()['memory_trends']
        self.assertEqual(trends['rising_roles'], [])
        self.assertEqual(trends['rising_anon_roles'], ['x11'])
        self.assertIsNone(trends['rising_total_anon'])
        self.assertEqual([w['root_anon_medians_kib']['x11'] for w in trends['windows']], [250, 1250, 2250])
        self.assertEqual(trends['windows'][0]['root_anon_medians_kib']['gtk'], 0)
        self.records[3]['roots']['x11']['pss_anon_kib'] = None
        trends = self.audit()['memory_trends']
        self.assertIsNone(trends['windows'][1]['root_anon_medians_kib']['x11'])
        self.assertEqual(trends['rising_anon_roles'], [])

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
        self.use_running_driver(os.getpid())
        audit = self.audit(trailing='{"cycle":')
        self.assertEqual(audit['status'], 'running')
        self.assertEqual(audit['driver_observation']['pid'], os.getpid())
        self.assertTrue(audit['trailing_partial_record'])
        self.assertEqual(audit['steady_cycles'], 2)
        self.report['status'] = 'finished'
        with self.assertRaisesRegex(ValueError, 'incomplete record'):
            self.audit(trailing='{"cycle":')

    def test_running_report_requires_a_matching_live_driver(self):
        self.write_report()
        self.report['status'] = 'running'
        audit = self.audit()
        self.assertEqual(audit['status'], 'unverified')
        self.assertEqual(audit['driver_observation']['reason'], 'missing_driver_identity')

        self.use_running_driver(os.getpid())
        self.report['driver_start_ticks'] += 1
        audit = self.audit()
        self.assertEqual(audit['status'], 'driver_exited')
        self.assertEqual(audit['driver_observation']['reason'], 'pid_start_mismatch')

        self.report['host_boot_id'] = 'another-boot'
        audit = self.audit()
        self.assertEqual(audit['status'], 'unverified')
        self.assertEqual(audit['driver_observation']['reason'], 'host_boot_id_mismatch')

    def test_exited_driver_leaves_the_running_report_readable(self):
        self.write_report()
        with subprocess.Popen(['/usr/bin/sleep', '30']) as child:
            try:
                self.use_running_driver(child.pid)
                self.assertEqual(self.audit()['status'], 'running')
                child.send_signal(signal.SIGSTOP)
                os.waitid(os.P_PID, child.pid, os.WSTOPPED)
                audit = self.audit()
                self.assertEqual(audit['status'], 'running')
                self.assertEqual(audit['driver_observation']['process_state'], 'T')
            finally:
                child.send_signal(signal.SIGCONT)
                child.terminate()
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            audit = self.audit()
            self.assertEqual(audit['status'], 'driver_exited')
            self.assertEqual(audit['driver_observation']['reason'], 'terminal_process_state')
            child.wait(timeout=5)
            audit = self.audit()
            self.assertEqual(audit['status'], 'driver_exited')
            self.assertEqual(audit['driver_observation']['reason'], 'pid_missing')
            self.assertEqual(audit['driver_status'], 'running')
            self.assertEqual(audit['steady_cycles'], 2)

    def test_atomic_terminal_report_takes_precedence_over_live_observation(self):
        self.write_report()
        self.use_running_driver(os.getpid())

        def finish(_result):
            terminal = self.directory/'terminal.json'
            terminal.write_text(json.dumps(dict(self.report, status='finished')))
            terminal.replace(self.directory/'result.json')
            return {'status': 'running'}

        with patch.dict(audit_report.__globals__, observe_driver=finish):
            audit = self.audit()
        self.assertEqual(audit['status'], 'short_run')
        self.assertEqual(audit['driver_status'], 'finished')
        self.assertNotIn('driver_observation', audit)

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
