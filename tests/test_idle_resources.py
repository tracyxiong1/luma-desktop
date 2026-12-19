from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
IDLE = runpy.run_path(str(SCRIPTS / 'measure-idle-resources.py'))


def process(start, own, waited=0):
    return dict(start_ticks=start, cpu_ticks=own, waited_child_ticks=waited, pss_kib=128)


class IdleCpuTests(unittest.TestCase):
    def test_installed_measurement_separates_harness_from_runtime(self):
        product = Path('/sealed')
        workspace = Path('/workspace')
        paths = IDLE['measured_sources'](workspace, product, True)
        for name in ('scripts/measure-idle-resources.py', 'scripts/validation_remote.py',
                     'scripts/releasectl.py', 'scripts/verify-release-bundle.py'):
            self.assertEqual(paths[name], workspace/name)
        for name in ('scripts/run-session.py', 'shell/Shell.qml', 'scripts/remote_exporter.py'):
            self.assertEqual(paths[name], product/name)

    def test_native_measurement_omits_remote_tools(self):
        root = SCRIPTS.parent
        paths = IDLE['measured_sources'](root, root, False)
        self.assertIn('crates/luma-compositor/src/winit/backend.rs', paths)
        self.assertNotIn('scripts/browser_fixture.py', paths)
        self.assertNotIn('scripts/releasectl.py', paths)

    def test_waited_child_cpu_replaces_live_ticks_without_double_counting(self):
        groups = [
            {5: process(14, 10, 3), 6: process(16, 22, 8)},
            {5: process(14, 15, 40)},
        ]
        self.assertEqual(IDLE['cpu_accounting'](groups), (12, 1, 'observed_with_waited_children'))

    def test_worker_reaped_between_samples_contributes_cpu(self):
        groups = [{5: process(14, 10, 3)}, {5: process(14, 11, 9)}]
        self.assertEqual(IDLE['cpu_accounting'](groups), (7, 0, 'observed_with_waited_children'))

    def test_missing_retired_worker_cpu_is_not_replaced_with_a_partial_total(self):
        groups = [
            {5: process(14, 10, 3), 6: process(16, 22)},
            {5: process(14, 50, 9), 6: process(25, 6)},
        ]
        self.assertEqual(IDLE['cpu_accounting'](groups), (None, 1, 'unaccounted_child_exit'))

    def test_stable_process_set_covers_the_intermediate_samples(self):
        groups = [
            {5: process(14, 10, 3)},
            {5: process(14, 11, 3), 6: process(16, 5)},
            {5: process(14, 12, 8)},
        ]
        readings = [dict(components={'browser': group}, coherent={'browser': True},
                         monotonic=index * 10, rendered_frames=0)
                    for index, group in enumerate(groups)]
        summary = IDLE['summarize'](readings)['components']['browser']
        self.assertFalse(summary['stable_process_set'])
        self.assertEqual(summary['cpu_ticks'], 7)
        self.assertEqual(summary['retired_processes'], 1)
        readings[1]['coherent']['browser'] = False
        summary = IDLE['summarize'](readings)['components']['browser']
        self.assertEqual(summary['cpu_accounting'], 'inconsistent_snapshot')
        self.assertIsNone(summary['cpu_percent_of_one_core'])
