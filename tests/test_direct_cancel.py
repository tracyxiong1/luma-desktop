"""Offline verifier checks. No browser, display or compositor is started."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    driver = runpy.run_path(str(SCRIPTS/'verify-direct-cancel.py'))
main = driver['main']
scope = main.__globals__


class DirectCancelTests(unittest.TestCase):
    def test_toolbar_requires_a_real_active_element_change(self):
        browser, canvas = Mock(), Mock()
        fit = browser.page.locator.return_value
        canvas.evaluate.return_value = False
        with self.assertRaises(AssertionError):
            driver['focus_away'](browser, canvas, True)
        fit.focus.assert_not_called()
        canvas.evaluate.return_value = True
        away = driver['focus_away'](browser, canvas, True)
        fit.focus.assert_called_once_with()
        browser.focus.assert_not_called()
        fit.evaluate.side_effect = [False, True]
        self.assertFalse(away())
        self.assertTrue(away())
        self.assertIn('document.activeElement === e', fit.evaluate.call_args.args[0])

    def test_external_focus_never_falls_back_to_toolbar(self):
        browser = Mock()
        away = driver['focus_away'](browser, Mock(), False)
        browser.focus.assert_called_once_with(driver['FOCUS_TARGET'])
        browser.page.evaluate.return_value = False
        self.assertFalse(away())
        browser.page.evaluate.assert_called_once_with('!document.hasFocus() && !document.hidden')
        browser.page.locator.assert_not_called()

    def test_firefox_window_must_match_fixture_and_digest(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        expected, actual = root/'firefox', root/'firefox-bin'
        expected.write_bytes(b'fixture')
        actual.write_bytes(b'fixture')
        browser = Mock()
        browser.browser.browser_type.name = 'firefox'
        with patch.dict(scope, Path=Mock(return_value=actual), browser_window_pid=lambda _: 23):
            info = driver['identify_browser'](browser, expected)
            self.assertEqual(info['sha256'], hashlib.sha256(b'fixture').hexdigest())
            self.assertEqual(info['pid'], 23)
            actual.write_bytes(b'changed')
            with self.assertRaises(AssertionError):
                driver['identify_browser'](browser, expected)

    def test_chord_preserves_both_buttons_and_rejects_partial_cleanup(self):
        check = driver['check_chord']
        def observe(mask):
            return driver['input_event'](bytes([5, mask, 0, 0, 0, 0]))

        check([observe(mask) for mask in (0, 1, 1, 5, 5, 1, 0)])
        for masks in ((1, 0), (1, 5, 4, 0), (1, 5, 0), (1, 3, 1, 0),
                      (1, 5, 1), (1, 0, 1, 5, 1, 0), (1, 5, 1, 0, 1, 0)):
            with self.subTest(masks=masks), self.assertRaises(AssertionError):
                check([observe(mask) for mask in masks])
        with self.assertRaises(AssertionError):
            check(['left', 'left+right', 'F24+', 'left', 'up', 'F24-'])

    def test_both_cancellations_require_the_first_release_inside_markers(self):
        check = driver['check_release']
        for drag, events in [(False, ['Super+', 'F24+', 'Super-', 'F24-']),
                             (True, ['left', 'F22+', 'F22-', 'F24+', 'up', 'F24-'])]:
            check(events, drag)
            with self.assertRaises(AssertionError):
                check(events[:-3] + [events[-2], 'F24+', 'F24-'], drag)
            with self.assertRaises(AssertionError):
                check(events + ['F24+'], drag)

    def test_external_reentry_requires_missed_blur_before_first_key(self):
        browser = Mock(env={'DISPLAY': ':358'})
        browser.display_lease.number = 358
        browser.page.evaluate.return_value = True
        for held in [False, True]:
            with self.subTest(held=held):
                x = Mock(side_effect=['12', '23', '', '13', driver['FOCUS_TARGET'], '', '13', '12', ''])
                presented = Mock(side_effect=[True, held, True])
                with patch('subprocess.check_output', x):
                    action = lambda: driver['release_outside'](browser, presented, lambda: 'owner', dict(browser_pid=23))
                    if held:
                        action()
                        self.assertEqual(x.call_args.args[0], ['xdotool', 'key', 'b'])
                    else:
                        with self.assertRaises(AssertionError):
                            action()
                        self.assertNotIn(['xdotool', 'key', 'b'], [c.args[0] for c in x.call_args_list])
                    self.assertEqual(x.call_args_list[5].args[0], ['xdotool', 'keyup', 'Super_L'])

    def test_firefox_external_is_default_and_scope_survives_failure(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        firefox = Path(__file__).resolve()
        args = ['verify-direct-cancel.py', '--installed-bundle', 'store', 'name']
        for flags, kind in [([], 'external-window'), (['--firefox-canvas-blur'], 'canvas-to-toolbar')]:
            target, verify = Mock(), Mock(side_effect=AssertionError('private link'))
            out = StringIO()
            with patch.dict(scope, verification_root=lambda _: root, DesktopTarget=lambda *_: target, verify=verify), \
                    patch.object(sys, 'argv', args + ['--firefox-executable', str(firefox), *flags]), redirect_stdout(out):
                self.assertEqual(main(), 1)
            target.check_seal.assert_called_once()
            self.assertEqual(verify.call_args.args[-2:], (firefox, bool(flags)))
            data = json.loads((Path(out.getvalue().strip())/'result.json').read_text())
            self.assertFalse(data['passed'])
            self.assertNotIn('private link', str(data))
            self.assertEqual(data['focus_scope'], kind)
        with patch.object(sys, 'argv', [*args, '--firefox-canvas-blur']), redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit) as failure:
            main()
        self.assertEqual(failure.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
