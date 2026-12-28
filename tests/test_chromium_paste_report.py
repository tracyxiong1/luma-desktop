from contextlib import nullcontext, redirect_stderr
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
PASTE = runpy.run_path(str(SCRIPTS/'verify-chromium-paste-menu.py'))
report_paste_error = PASTE['report_paste_error']


class PasteInputTests(unittest.TestCase):
    def test_hd_cannot_fall_back_to_an_rfb_transport(self):
        parse = PASTE['paste_parser']().parse_args
        self.assertFalse(parse([]).direct_desktop)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
            parse(['--direct-desktop', '--remote-input'])
        self.assertEqual(failure.exception.code, 2)

    def test_hd_has_its_own_browser_identity_and_retires_after_a_failed_check(self):
        args = PASTE['paste_parser']().parse_args(['--direct-desktop'])
        result = dict(browser='desktop Chrome')
        viewer = Mock(display=':121', pids=[])
        viewer.close.return_value = dict(phase='fenced')
        control = object()

        def open_viewer(*arguments):
            arguments[-1]['browser'] = {'version': 'viewer Chromium'}
            return viewer

        with (patch('validation_remote.HDViewer', side_effect=open_viewer),
              patch('validation_remote.pin_paths', return_value=nullcontext({})),
              patch('validation_remote.display_retired', return_value=(True, {}))):
            with self.assertRaisesRegex(AssertionError, 'selection changed'):
                with PASTE['desktop_input'](args, None, {}, None, None, control, result) as remote:
                    self.assertIs(remote, viewer)
                    raise AssertionError('selection changed')
        viewer.close.assert_called_once_with(control)
        self.assertEqual(result['browser'], 'desktop Chrome')
        self.assertEqual(result['direct_viewer']['browser']['version'], 'viewer Chromium')
        self.assertEqual(result['direct_viewer']['retirement'], {'phase': 'fenced'})
        self.assertTrue(result['direct_viewer']['cleanup'])

    def test_secondary_close_failure_does_not_hide_the_menu_failure(self):
        args = PASTE['paste_parser']().parse_args(['--remote-input'])
        result = {}
        remote = Mock()
        remote.close.side_effect = RuntimeError('retirement failed')
        with patch('validation_remote.RemoteInput', return_value=remote):
            with self.assertRaisesRegex(AssertionError, 'paste changed'):
                with PASTE['desktop_input'](args, None, {}, None, None, None, result):
                    raise AssertionError('paste changed')
        self.assertIn('retirement failed', result['input_cleanup_error'])


class PasteReportTests(unittest.TestCase):
    def test_probe_preserves_selection_offsets_without_copying_page_text(self):
        events = PASTE['paste_events_from_trace']
        trace = ('LUMA_PROBE_INPUT {"type":"keydown","key":"v"}\n'
                 'LUMA_PROBE_INPUT {"type":"paste","pasteSelection":[26,0,26]}\n'
                 'LUMA_PROBE_INPUT {"type":"beforeinput","inputType":"insertFromPaste","pasteSelection":[26,0,26]}\n'
                 'LUMA_PROBE_INPUT {"type":"input","inputType":"insertFromPaste","value":"","pasteSelection":[0,0,0]}')
        rows = events(trace)
        self.assertEqual([row['type'] for row in rows], ['paste', 'beforeinput', 'input'])
        self.assertEqual([row['pasteSelection'] for row in rows], [[26, 0, 26], [26, 0, 26], [0, 0, 0]])
        self.assertTrue(all('value' not in row and 'key' not in row for row in rows))
        self.assertNotIn('pasteSelection', events('LUMA_PROBE_INPUT {"type":"paste"}')[0])

    def test_probe_rejects_an_unknown_length_and_inconsistent_offsets(self):
        for numbers in ('null,0,26', '26,0,27', '26,3,2', '26,false,0'):
            with self.subTest(numbers=numbers), self.assertRaises(AssertionError):
                PASTE['paste_events_from_trace']('LUMA_PROBE_INPUT {"type":"paste","pasteSelection":[' + numbers + ']}')

    def test_withdrawal_checks_the_whole_menu_and_the_exact_source(self):
        check = PASTE['withdrawn_menu_result']
        other = [dict(source_generation=1)]
        closed = 'xdg_popup#8.popup_done()\nxdg_popup#8.destroy()'
        self.assertTrue(check(True, closed, other, 2)['passed'])
        self.assertFalse(check(False, closed, other, 2)['passed'])
        for separator in ('#', '@'):
            result = check(True, f'wl_data_offer{separator}6.receive(\n'+closed, other, 2)
            self.assertFalse(result['passed'])
            self.assertEqual(result['requests_since_menu_open'], 1)
        result = check(True, closed, [*other, dict(source_generation=2, bytes=0)], 2)
        self.assertFalse(result['passed'])
        self.assertEqual(result['source_sends'], 1)

    def test_all_observed_failures_are_reported_together(self):
        result = dict(require_sensitive_menu_preservation=True, sensitive_menu_live_empty=True,
                      transfer=dict(editor_text_preserved=False),
                      menu_boundaries=dict(withdrawn_before_action=dict(passed=True),
                                           focus_changed_before_eof=dict(passed=False)),
                      source_exit=dict(editor_text_preserved=False))
        error = AssertionError('original failure')
        report_paste_error(result, error)
        self.assertEqual(result['menu_preservation_failures'], ['live_empty', 'focus_changed_before_eof', 'source_exit'])
        self.assertTrue(result['error'].startswith('original failure'))
        for name in result['menu_preservation_failures']:
            self.assertIn(name, result['error'])
            self.assertIn(name, error.__notes__[0])

    def test_withdrawal_before_and_during_the_read_are_distinct(self):
        result = dict(require_sensitive_menu_preservation=True, sensitive_menu_live_empty=False,
                      transfer=dict(editor_text_preserved=False))
        report_paste_error(result, AssertionError())
        self.assertEqual(result['menu_preservation_failures'], ['withdrawn_during_read'])
        result['transfer']['editor_text_preserved'] = True
        result['menu_boundaries'] = dict(withdrawn_before_action=dict(passed=False))
        report_paste_error(result, AssertionError())
        self.assertEqual(result['menu_preservation_failures'], ['withdrawn_before_action'])

    def test_missing_evidence_and_non_strict_controls_are_not_failures(self):
        partial = dict(require_sensitive_menu_preservation=True, transfer=dict(browser_requests=1),
                       menu_boundaries={}, source_exit={})
        for result in (partial, dict(transfer=dict(editor_text_preserved=False))):
            report_paste_error(result, RuntimeError('interrupted'))
            self.assertNotIn('menu_preservation_failures', result)
            self.assertEqual(result['error'], 'interrupted')


if __name__ == '__main__':
    unittest.main()
