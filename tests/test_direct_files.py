"""Offline checks for the direct Files verifier. No browser or session is started."""
import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    FILES = runpy.run_path(str(SCRIPTS/'verify-direct-files.py'))


class DirectFilesTests(unittest.TestCase):
    def test_only_one_stable_session_window(self):
        app = dict(id='app', desktop_id='org.luma.Files.desktop', identity_source='session_launch')
        window = dict(pid=22, id=99, client_generation=3, window_generation=4, application='app',
                      app_id='org.luma.Files', mapped=True, buffer=True, visible=True, layout_pending=False)
        state = dict(windows=[window], applications=[app])
        identify = FILES['files_identity']
        original = identify(state)
        self.assertEqual(original['pid'], 22)
        for key in ('pid', 'id', 'client_generation', 'window_generation'):
            with patch.dict(window, {key: 999}):
                self.assertNotEqual(identify(state), original)
        for field, value in [('mapped', False), ('buffer', False), ('visible', False), ('layout_pending', True)]:
            with patch.dict(window, {field: value}):
                self.assertIsNone(identify(state))
        with patch.dict(app, identity_source='app_id'):
            self.assertIsNone(identify(state))
        state['windows'].append(dict(window, id=100))
        self.assertIsNone(identify(state))

    def attempt(self, *, replacement=None, denial=409, handshake='1'):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            log = root/'remote-exporter-1.log'
            log.write_bytes(b'Using tight encoding for client\n')
            offset = log.stat().st_size
            old = dict(source_epoch='fixture', phase='active', delivery='control', owner_pid=9, owner_generation=4,
                       lease_generation=10, browser_lease='old-private', terminal_count=4, expected_terminal=5)
            new = old | dict(lease_generation=11, browser_lease='new-private', terminal_count=5, expected_terminal=6)
            new.update(replacement or {})
            owner = dict(old)
            page = Mock(url='http://example.invalid/?lite=1&hd=1')
            page.evaluate.return_value = dict(connected=True, interactive=True, hd=True, bandwidth_mode='automatic',
                                              dpr=2, width=2048, height=1344)
            viewer = FILES['ViewerMeasurement'](page)

            def negotiated(receipt):
                viewer.on_socket(SimpleNamespace(url='/websocket?interactive=1&receipt='+receipt+'&images=1'))

            negotiated('1')
            control = Mock()
            output = dict(width=1024, height=672, physical_width=2048, physical_height=1344, scale=2,
                          configuration_id=21, presented_configuration_id=21)
            control.state.return_value = dict(state=dict(outputs=[output]))
            control.request.return_value = dict(keyboard_pressed_count=0, keyboard_forwarded_pressed_count=0,
                pointer_internal_pressed_count=0, pointer_buttons_pressed=0, pointer_grabbed=False,
                keyboard_modifiers={'serialized': {}})
            desk = SimpleNamespace(run=root, page=page, owner=lambda: owner.copy(), control=control,
                session=dict(remote_input_source='fixture', remote={'pid':9}), ready=Mock(),
                post=Mock(return_value=(denial, {'error':'stale_connection'})), leases=[old['browser_lease']])

            def click(selector):
                if selector == '#disconnect':
                    owner.update(phase='fenced')
                    return
                self.assertEqual(selector, '#reconnect')
                self.assertEqual(owner['phase'], 'fenced')
                owner.update(new)
                desk.leases.append(new['browser_lease'])
                negotiated(handshake)
                with log.open('ab') as output:
                    output.write(b'Using tight encoding for client\n')

            page.locator.side_effect = lambda selector: SimpleNamespace(click=lambda: click(selector))
            result = dict(initial=FILES['hd'](desk, viewer, 1))
            reconnect = FILES['reconnect']
            encoding = Mock(wraps=reconnect.__globals__['wait_for_frame_encoding'])
            with patch.dict(reconnect.__globals__, wait_for_frame_encoding=encoding):
                reconnect(desk, viewer, result)
            desk.post.assert_called_once_with('/files/list', lease='old-private')
            encoding.assert_called_once_with(log, 'tight', offset)
            self.assertNotIn('private', json.dumps(result))
            self.assertTrue(result['stale_lease_denied'])

    def test_fresh_lease_new_encoding_and_redacted_result(self):
        self.attempt()

    def test_wrong_lease_gateway_or_unfinished_terminal_is_rejected(self):
        for change in [dict(source_epoch='changed'), dict(owner_pid=10), dict(browser_lease='old-private'),
                       dict(owner_generation=5), dict(lease_generation=10), dict(terminal_count=4)]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.attempt(replacement=change)

    def test_old_connection_access_and_missing_receipts_are_rejected(self):
        with self.assertRaises(AssertionError):
            self.attempt(denial=200)
        with self.assertRaises(ValueError):
            self.attempt(handshake='0')


if __name__ == '__main__':
    unittest.main()
