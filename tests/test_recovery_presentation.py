"""The opt-in timeline must retain every generation and presentation check."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from validation_shell_supervision import activation_target, editor_dock_button, presented_shell


class RecoveryEditorTests(unittest.TestCase):
    def setUp(self):
        self.original = dict(id=4, pid=17, window_generation=2, client_generation=8, application=6)
        self.target = dict(self.original, application=7)
        self.geometry = dict(x=25, y=10, width=55, height=72, visible=True, enabled=True)
        self.window = dict(self.target, mapped=True, buffer=dict(scale=1))
        self.app = dict(id=3, root_window_ids=[4], application_id=7)
        self.button = dict(key='application:3', application=7)
        self.control = dict(key='application:3', in_view=True, geometry=self.geometry)
        self.diagnostic = dict(state=dict(windows=[self.window]), dock_applications=[self.app],
                               switcher_ui=dict(dock_buttons=[self.button], dock_controls=[self.control]))

    def test_catalog_resolution_changes_only_the_pre_fault_application_association(self):
        baseline = activation_target(self.original, {'4': self.target})
        self.assertEqual(baseline['application'], 7)
        self.assertIsNone(editor_dock_button(self.diagnostic, self.original))
        self.assertIs(editor_dock_button(self.diagnostic, baseline), self.geometry)
        for key in ('id', 'pid', 'client_generation', 'window_generation'):
            with self.subTest(key=key), self.assertRaises(AssertionError):
                activation_target(self.original, {'4': dict(self.target, **{key: 91})})

    def test_wrong_or_not_yet_presented_dock_control_is_never_clicked(self):
        for obj, changes in ((self.window, dict(id=1, pid=32, window_generation=5, client_generation=2,
                                                application=6, mapped=False, buffer=None)),
                             (self.app, dict(root_window_ids=[3], application_id=6, id=2)),
                             (self.button, dict(key='application:9', application=6)),
                             (self.control, dict(in_view=False, key='application:5')),
                             (self.geometry, dict(visible=False, enabled=False))):
            for key, value in changes.items():
                with self.subTest(key=key), patch.dict(obj, {key: value}):
                    self.assertIsNone(editor_dock_button(self.diagnostic, self.target))
        self.assertIs(editor_dock_button(self.diagnostic, self.target), self.geometry)


class PresentationAttempts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run_dir = Path(temporary.name)
        self.session = dict(shell_pid=20, shell_status='running', shell_ready_ns=42)
        self.windows = [dict(id=i, pid=20, mapped=True, visible=True, buffer=True, shell_panel=role)
                        for i, role in enumerate(('dock', 'menu_bar'), 1)]
        self.ui = dict(application_service_ready=True, state=dict(windows=self.windows),
                       dock_actions=dict(shell_generation='5'))
        self.metrics = dict(shell_registration=dict(pid=20, generation=5), presented_windows=[1, 2])
        self.control = Mock()
        self.state = dict(shell_connected=True, windows=self.windows)
        self.control.state.return_value = dict(state=self.state)
        self.control.request.return_value = self.metrics
        self.attempts = []

    def observe(self, *, tracing=True):
        for file, data in [('session', self.session), ('shell-state', self.ui)]:
            (self.run_dir/(file+'.json')).write_text(json.dumps(data))
        result = presented_shell(self.control, self.run_dir, previous=19,
                                 attempts=self.attempts if tracing else None)
        for sample in self.attempts:
            self.assertEqual(list(sample.values()), sorted(sample.values()))
            self.assertTrue(all(type(t) is int for t in sample.values()))
        return result

    def test_disabled_has_same_queries_and_results_without_clock_reads(self):
        with patch('validation_shell_supervision.time.monotonic_ns', side_effect=AssertionError):
            expected = self.observe(tracing=False)
        self.assertFalse(self.attempts)
        self.assertEqual(self.observe(), expected)
        self.assertEqual(expected[3], 5)
        self.assertEqual([c[0] for c in self.control.method_calls], ['state', 'request'] * 2)
        self.control.request.assert_called_with('metrics')
        self.assertEqual(list(self.attempts[-1]), ['start', 'session', 'snapshot', 'panels', 'diagnostic',
                                                   'directory', 'metrics', 'registration', 'generation', 'presented'])

    def test_restarting_or_old_supervisor_pid_does_not_probe_core(self):
        for key, value in [('shell_pid', 19), ('shell_status', 'restarting'), ('shell_ready_ns', None)]:
            with patch.dict(self.session, {key: value}):
                self.assertIsNone(self.observe())
        self.assertFalse(self.control.method_calls)
        self.assertFalse(self.attempts)

    def test_absent_or_stale_panels_and_cold_directory_do_not_request_metrics(self):
        for role in self.windows:
            for key, value in [('pid', 19), ('buffer', False), ('mapped', False), ('visible', False)]:
                with patch.dict(role, {key: value}):
                    self.assertIsNone(self.observe())
                    self.assertEqual(next(reversed(self.attempts[-1])), 'snapshot')
        with patch.dict(self.state, shell_connected=False):
            self.assertIsNone(self.observe())
        for replacement in [dict(application_service_ready=False), dict(state=dict(windows=[]))]:
            with patch.dict(self.ui, replacement):
                self.assertIsNone(self.observe())
                self.assertEqual(next(reversed(self.attempts[-1])), 'diagnostic')
        self.control.request.assert_not_called()

    def test_registration_generation_and_presented_ids_still_required(self):
        for stage, replacement in [('metrics', dict(shell_registration=None)),
                                   ('metrics', dict(shell_registration=dict(pid=19, generation=5))),
                                   ('registration', dict(shell_registration=dict(pid=20, generation=6))),
                                   ('generation', dict(presented_windows=[1]))]:
            with patch.dict(self.metrics, replacement):
                self.assertIsNone(self.observe())
                self.assertEqual(next(reversed(self.attempts[-1])), stage)
        self.assertTrue(self.observe())
        self.assertEqual(len(self.attempts), 5)

    def test_rpc_exception_remains_visible(self):
        self.control.request.side_effect = TimeoutError('query')
        with self.assertRaisesRegex(TimeoutError, 'query'):
            self.observe()
        self.assertEqual(next(reversed(self.attempts[-1])), 'directory')


if __name__ == '__main__':
    unittest.main()
