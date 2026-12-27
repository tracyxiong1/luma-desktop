import copy
from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
reporter = runpy.run_path(str(SCRIPTS/'report-hd-recovery.py'))
replay = reporter['replay_cycles']


def trace(index, start):
    return dict(startup_phases_seconds=dict(entry=.005, ready=.6))


def fixture(*, late=False):
    rows = []
    for i in (1, 2):
        start = i * 3_000_000_000
        # The second cycle misses the budget from the signal even in a passing run.
        elapsed = 1_000_000_000 if i == 1 else 2_000_000_000 - int(not late)
        rows.append(dict(cycle=i, shell_generation=i+1, old_pid=100+i, pid=101+i,
                         fault_sent_ns=start - 100_000_000, detected_ns=start,
                         viewer_removed_ns=start + 50_000_000, started_ns=start + 1_000_000,
                         ready_ns=start + 800_000_000, panels_checked_ns=start + 900_000_000,
                         pixels_ns=start + elapsed, detected_to_pixels_seconds=elapsed / 1e9,
                         pixels={'menu bar': [222, 224, 227], 'Dock': [94, 209, 250],
                                 'Dock top': [251, 122, 101], 'Dock bottom': [249, 99, 152]},
                         workspace_menus=dict(dock_desktops=False, dock_menus=False, menu_bar=False),
                         application_menu_instantiated=False, switcher_instantiated=False, dock_hint_instantiated=False,
                         **trace(i, start)))
    last = rows[-1]['detected_to_pixels_seconds']
    return dict(cycles=rows, initial_shell=101, initial_ready_ns=123, passed=not late,
                over_budget_cycles=[2] if late else [], median_seconds=(1 + last) / 2,
                maximum_seconds=last, p95_seconds=last, p99_seconds=last)


class RecoveryReportTests(unittest.TestCase):
    def test_extra_frame_needs_a_clock_commit_and_then_a_stable_interval(self):
        check = reporter['check_idle']
        tick = dict(clock_before='06:00', clock_after='06:01', trace_complete=True, clock_credit=1,
                    frames_in_800ms=2, frames=[dict(surface_commits={'menu_bar': 1}), dict(surface_commits=None)])
        stable = dict(tick, clock_before='06:01', clock_credit=0, frames_in_800ms=0, frames=[])
        check([tick, stable])
        for invalid in ([], [tick], [dict(tick, clock_before='06:01'), stable],
                        [dict(stable, frames_in_800ms=1)], [dict(stable, trace_complete=False)]):
            with self.assertRaises(ValueError):
                check(invalid)

    def test_distinguishes_the_two_clocks_before_rounding(self):
        report = replay(fixture(), 2, trace)
        self.assertTrue(report['passed'])
        self.assertEqual(report['peak_cycle'], 2)
        self.assertEqual(report['from_signal_at_least_2s'], [2])
        self.assertEqual(report['detected_to_pixels_ns'][-1], 1_999_999_999)
        self.assertEqual(report['summary_ms']['detected_to_pixels'][-1], 2000)
        over = replay(fixture(late=True), 2, trace)
        self.assertFalse(over['passed'])
        self.assertEqual(over['over_budget_cycles'], [2])

    def test_rejects_partial_runs_or_hidden_misses(self):
        with self.assertRaises(ValueError):
            replay(fixture(), 100, trace)
        for override in (dict(passed=True), dict(over_budget_cycles=[]), dict(p95_seconds=1.9)):
            with self.subTest(override=override), self.assertRaises(ValueError):
                replay(dict(fixture(late=True), **override), 2, trace)

    def test_rejects_crossed_sessions_stale_frames_and_changed_logs(self):
        first = fixture()
        for change in (dict(old_pid=101), dict(shell_generation=2), dict(viewer_removed_ns=0),
                       dict(fault_sent_ns=1), dict(ready_ns=1), dict(detected_to_pixels_seconds=1.8),
                       dict(dock_hint_instantiated=True), dict(startup_phases_seconds=dict(entry=0))):
            current = copy.deepcopy(first)
            current['cycles'][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                replay(current, 2, trace)
        first['cycles'][1]['pixels']['Dock top'] = [100, 100, 100]
        with self.assertRaises(ValueError):
            replay(first, 2, trace)
