"""Exercise IME viewer checks without a desktop, browser, or input daemon."""
import base64
from contextlib import redirect_stderr
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    ime = runpy.run_path(str(SCRIPTS/'verify-ime-focus.py'))
    Viewer = runpy.run_path(str(SCRIPTS/'verify-remote-dual-output.py'))['Viewer']


class ImeFocusTests(unittest.TestCase):
    def test_direct_is_opt_in_and_incompatible_with_stock_x11_capture(self):
        for args, added, excluded in (([], '--with-remote', '--direct-desktop'),
                                      (['--direct-desktop'], '--direct-desktop', '--with-remote')):
            with patch.object(sys, 'argv', ['verify-ime-focus.py', *args]), \
                    patch('subprocess.Popen', side_effect=RuntimeError('stop before launch')) as launch:
                with self.assertRaisesRegex(RuntimeError, 'stop before launch'):
                    ime['main']()
                flags = launch.call_args.args[0]
                self.assertTrue({'--with-demo', '--with-ime', added} <= set(flags))
                self.assertNotIn(excluded, flags)
        with patch.object(sys, 'argv', ['verify-ime-focus.py', '--direct-desktop', '--stock-capture']), \
                patch('subprocess.Popen') as launch, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                ime['main']()
            launch.assert_not_called()

    def test_only_ime_button_skips_navigation_wait_and_click_errors_are_final(self):
        for selector in ('#ime', '#disconnect', '#reconnect'):
            page = Mock()
            locator = page.locator.return_value
            locator.click.side_effect = ime['PlaywrightError']('click failed')
            with self.assertRaisesRegex(ime['PlaywrightError'], 'click failed'):
                ime['toolbar_click'](page, selector)
            page.locator.assert_called_once_with(selector)
            locator.click.assert_called_once_with(**({'no_wait_after': True} if selector == '#ime' else {}))

    def test_native_firefox_uses_real_scaled_mouse_input(self):
        viewer = Viewer.__new__(Viewer)
        viewer.native_browser_zoom = True
        page = viewer.page = Mock()
        page.evaluate.return_value = 2
        locator = page.locator.return_value
        locator.bounding_box.return_value = dict(x=11, y=21, width=30, height=22)
        ime['toolbar_click'](page, '#ime', viewer)
        page.mouse.click.assert_called_once_with(52, 64)
        locator.click.assert_not_called()
        locator.is_enabled.return_value = False
        with self.assertRaises(AssertionError):
            ime['toolbar_click'](page, '#ime', viewer)
        self.assertEqual(page.mouse.click.call_count, 1)

    def test_wire_observation_retains_only_key_frames_and_labels_its_clock(self):
        frames = [b'\x04'+bytes(7), b'\xff\x00'+bytes(10), b'\x05'+bytes(5), b'not a key']
        page, wire = Mock(), []
        self.assertIn('Playwright', ime['observe_keys'](page, None, wire))
        opened = page.on.call_args.args[1]
        other = Mock(url='ws://localhost/audio')
        opened(other)
        other.on.assert_not_called()
        socket = Mock(url='ws://localhost/websocket?lease=private')
        opened(socket)
        for frame in [*frames, 'text']:
            socket.on.call_args.args[1](frame)
        self.assertEqual([item['hex'] for item in wire], [f.hex() for f in frames[:2]])
        self.assertNotIn('private', str(wire))

        cdp, wire = Mock(), []
        self.assertIn('CDP', ime['observe_keys'](page, cdp, wire))
        for index, frame in enumerate(frames):
            cdp.on.call_args.args[1](dict(response=dict(opcode=2, payloadData=base64.b64encode(frame)),
                                          timestamp=index))
        self.assertEqual(wire, [dict(monotonic=i, hex=f.hex()) for i, f in enumerate(frames[:2])])

    def test_metrics_drop_the_private_lease_and_keep_its_generation(self):
        control = Mock()
        control.request.return_value = dict(ime_gate={}, remote_input=dict(browser_lease='secret', lease_generation=3))
        self.assertEqual(ime['report_metrics'](control), dict(ime_gate={}, remote_input=dict(lease_generation=3)))

    def test_browser_failure_reports_location_without_link_or_lease(self):
        try:
            raise ime['PlaywrightError']('page?lease=secret#token=private')
        except ime['PlaywrightError'] as error:
            site = ime['failure_site'](error)
        self.assertEqual(site['error'], ime['PlaywrightError'].__name__)
        self.assertRegex(site['frames'][-1], r'^test_ime_focus\.py:\d+$')
        self.assertNotRegex(str(site), 'page|private|secret')

    def test_same_window_id_cannot_hide_a_new_surface_or_process(self):
        window = dict(id=5, pid=42, window_generation=6, active=True)
        for field in ('id', 'pid', 'window_generation'):
            self.assertNotEqual(ime['editor_identity'](window), ime['editor_identity'](dict(window, **{field: 7})))

    def test_reconnect_requires_one_retired_lease_on_same_gateway(self):
        original = dict(phase='active', browser_lease='first', source_epoch='source', owner_generation=2,
                        lease_generation=3, terminal_count=2, expected_terminal=3)
        current = dict(original, browser_lease='second', lease_generation=4, terminal_count=3)
        changed = ime['new_lease']
        self.assertEqual(changed(original, current), 4)
        self.assertFalse(changed(original, original))
        self.assertFalse(changed(original, {'phase': 'fenced'}))
        for bad in (dict(source_epoch='other'), dict(lease_generation=3), dict(owner_generation=3),
                    dict(terminal_count=2), dict(terminal_count=4), dict(browser_lease='')):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                changed(original, dict(current, **bad))
