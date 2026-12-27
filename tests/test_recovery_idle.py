import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
recovery = runpy.run_path(str(SCRIPTS/'verify-recovery.py'))
measure_idle_scene = recovery['measure_idle_scene']
startup_timings = recovery['startup_timings']
BEFORE, AFTER = '06:39', '06:40'
MENU, APP, DOCK = {'menu_bar': 1}, {'application': 1}, {'dock': 2}


class RecoveryTimingTests(unittest.TestCase):
    def setUp(self):
        self.log = Path(self.enterContext(tempfile.TemporaryDirectory()))/'shell.log'
        self.names = ['entry', 'imports', 'gui', 'appearance', 'desktop', 'qml_begin', 'qml_loaded', 'ready']

    def sample(self, *, legacy=False, cpu=True):
        names = [n for n in self.names if not legacy or n not in ('appearance', 'desktop')]
        lines = []
        for i, name in enumerate(names, 1):
            lines.append(f'Shell startup {name} {i*1000000}')
            if cpu:
                lines.append(f'Shell cpu {name} {i*1500000} {i*600000}')
        return '\n'.join(lines)

    def test_supervisor_clock_does_not_enter_cpu_intervals(self):
        self.log.write_text(self.sample())
        metrics = startup_timings(self.log, 1300000)
        self.assertEqual(metrics['startup_phases_seconds']['entry'], -.0003)
        # The process includes workers and can spend more CPU time than wall time.
        self.assertEqual(metrics['startup_cpu_phases_seconds'], dict.fromkeys(self.names[1:], .0015))
        self.assertEqual(metrics['startup_gui_cpu_phases_seconds'], dict.fromkeys(self.names[1:], .0006))

    def test_previous_shells_keep_their_original_phases(self):
        for legacy in (True, False):
            self.log.write_text(self.sample(legacy=legacy, cpu=False))
            metrics = startup_timings(self.log, 0)
            self.assertEqual(list(metrics), ['startup_phases_seconds'])
            self.assertEqual('appearance' in metrics['startup_phases_seconds'], not legacy)
            self.assertEqual(metrics['startup_phases_seconds']['ready'], .001)

    def test_partial_repeated_or_decreasing_samples_never_become_timings(self):
        text = self.sample()
        for sample in (text.rsplit('\n', 1)[0], text + '\n' + text, text.replace('1500000 ', '9000000 '),
                       text.replace(' 1200000\n', ' 0\n'), text.replace('imports 2000000', 'imports 1')):
            self.log.write_text(sample)
            with self.assertRaises(AssertionError):
                startup_timings(self.log, 0)


class RecoveryIdleTests(unittest.TestCase):
    def check_samples(self, intervals, *, credits=None, tracing=False,
                      require_rollover=False, reset_generation=False):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            clock = run/'shell-state.json'
            clock.write_text(json.dumps({'top_panel': {'clock': BEFORE}}))
            elapsed, generation = 0, 1
            enabled = tracing
            switches, frames, samples = [], [], []
            intervals = iter(intervals)

            def sleep(seconds):
                nonlocal elapsed, generation
                label, commits = next(intervals)
                elapsed += seconds
                clock.write_text(json.dumps({'top_panel': {'clock': label}}))
                for source in commits:
                    frame = {'index': len(frames)+1}
                    if source is not None:
                        frame['surface_commits'] = source
                    frames.append(frame)
                if reset_generation:
                    generation += 1

            def request(command, **params):
                nonlocal enabled, generation
                if command == 'trace_frames':
                    enabled = params['enabled']
                    switches.append(enabled)
                    generation += 1
                    return {'status': 'accepted'}
                self.assertEqual(command, 'metrics')
                return {'rendered_frames': len(frames), 'frame_trace': {'enabled': enabled,
                        'generation': generation, 'total': len(frames), 'samples': list(frames)}}

            with patch.dict(measure_idle_scene.__globals__,
                            time=SimpleNamespace(sleep=sleep, monotonic=lambda: elapsed)):
                control = SimpleNamespace(request=request)
                if credits is None:
                    with self.assertRaises(AssertionError) as caught:
                        measure_idle_scene(control, run, samples, require_clock_rollover=require_rollover)
                    self.assertEqual(caught.exception.args[0], samples[-1])
                else:
                    sample = measure_idle_scene(control, run, samples, require_clock_rollover=require_rollover)
                    self.assertEqual(sample, samples[-1])
                    self.assertEqual([item['clock_credit'] for item in samples], credits)
            self.assertEqual(enabled, tracing)
            self.assertEqual(switches, [] if tracing else [True, False])

    def test_stable_clock_allows_at_most_one_frame(self):
        for commits, credits in (([], [0]), ([APP], [0]), ([MENU, APP], None)):
            with self.subTest(commits=commits):
                self.check_samples([(BEFORE, commits)], credits=credits)

    def test_clock_rollover_excuses_only_one_menu_only_frame(self):
        cases = [
            ([MENU, {}], [1, 0]),
            ([APP, DOCK], None),
            ([MENU | APP, {}], None),
            ([MENU, {}, DOCK], None),
        ]
        for commits, credits in cases:
            with self.subTest(commits=commits):
                self.check_samples([(AFTER, commits), (AFTER, [])], credits=credits)

    def test_missing_classification_cannot_excuse_an_extra_frame(self):
        self.check_samples([(BEFORE, [None])], credits=[0])
        self.check_samples([(AFTER, [None, None])])

    def test_waits_for_rollover_then_stable_sample_without_resetting_existing_trace(self):
        self.check_samples([(BEFORE, []), (AFTER, [MENU]), (AFTER, [])], credits=[0, 1, 0],
                           tracing=True, require_rollover=True)

    def test_trace_generation_change_fails(self):
        self.check_samples([(BEFORE, [])], reset_generation=True)
