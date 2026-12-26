from pathlib import Path
import runpy
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
PASTE = runpy.run_path(str(SCRIPTS/'verify-chromium-paste-menu.py'))
report_paste_error = PASTE['report_paste_error']


class PasteReportTests(unittest.TestCase):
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
