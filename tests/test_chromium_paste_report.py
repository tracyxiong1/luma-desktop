from pathlib import Path
import runpy
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
report_paste_error = runpy.run_path(str(SCRIPTS/'verify-chromium-paste-menu.py'))['report_paste_error']


class PasteReportTests(unittest.TestCase):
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
