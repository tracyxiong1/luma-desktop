"""Offline checks for the HD audio verifier. No desktop or browser is launched."""
from contextlib import nullcontext, redirect_stderr
import io
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    AUDIO = runpy.run_path(str(SCRIPTS/'verify-remote-audio.py'))


class DirectAudioTests(unittest.TestCase):
    def setUp(self):
        self.owner = dict(phase='active', delivery='control', source_epoch=2, owner_pid=7, browser_lease='private',
                          owner_generation=1, lease_generation=4, terminal_count=3, expected_terminal=4)
        self.output = dict(configuration_id=4, presented_configuration_id=4, scale=2, width=800, height=600,
                           physical_width=1600, physical_height=1200)
        page, control = Mock(), Mock()
        page.url = 'http://127.0.0.1/?lite=1&hd=1'
        page.evaluate.return_value = dict(connected=True, interactive=True, hd=True, bandwidth_mode='automatic',
                                          dpr=2, width=1600, height=1200)
        control.state.return_value = {'state': {'outputs': [self.output]}}
        self.desk = SimpleNamespace(page=page, control=control, owner=lambda: self.owner, leases=['private'],
                                    measurement=AUDIO['ViewerMeasurement'](page),
                                    session=dict(remote_input_source=2, remote=dict(pid=7)))
        self.desk.measurement.on_socket(SimpleNamespace(
            url='ws://127.0.0.1/websocket?interactive=1&receipt=1&images=3&lease=private'))

    def test_connection_only_retains_public_fields(self):
        connection = AUDIO['direct_connection'](self.desk)
        self.assertNotIn('private', json.dumps(connection))
        self.assertEqual(connection['viewer']['handshake'], dict(interactive=True, receipt=True, images=3))
        self.assertEqual(connection['expected_terminal'], 4)

    def test_lease_gateway_source_and_presented_output_are_required(self):
        for target, changes in (
            (self.owner, dict(delivery='x11', phase='blocked', source_epoch=3, owner_pid=8, browser_lease='stale')),
            (self.output, dict(presented_configuration_id=3, scale=1, physical_width=800, physical_height=600)),
        ):
            for name, value in changes.items():
                with self.subTest(name=name), patch.dict(target, {name: value}), self.assertRaises(AssertionError):
                    AUDIO['direct_connection'](self.desk)

    def test_legacy_socket_and_extra_handshake_fail(self):
        observed, = self.desk.measurement.handshakes
        with patch.dict(observed, interactive=False), self.assertRaises(ValueError):
            AUDIO['direct_connection'](self.desk)
        self.desk.measurement.handshakes.append(observed)
        with self.assertRaises(ValueError):
            AUDIO['direct_connection'](self.desk)

    def test_old_bundle_path_is_still_x11_with_its_own_profile(self):
        launch = Mock(return_value=nullcontext('session'))
        with AUDIO['bundle_launch']({'launch': launch}, 'store', 'name', Path('base/run'), 'home', {}, False):
            pass
        launch.assert_called_once_with('store', Path('base/run'), 'home', Path('base/profile'),
                                       bundle='name', remote=True, with_audio=True)

    def test_playback_belongs_to_the_actual_browser_window(self):
        speaker = object()
        sink = dict(index=5, name=AUDIO['SINK'])
        stream = dict(sink=5, properties={'application.process.id': '71'})
        query = AUDIO['browser_stream']
        with patch.dict(query.__globals__, audio_call=Mock(side_effect=[[sink], [stream]])), \
                patch.object(Path, 'read_text', return_value='71 (audio) child) S 70 7'):
            self.assertEqual(query(speaker, 70), 71)
        with patch.dict(query.__globals__, audio_call=Mock(side_effect=[[sink], [stream]])), \
                patch.object(Path, 'read_text', return_value='71 (other) S 1 7'), self.assertRaises(AssertionError):
            query(speaker, 70)
        for streams in ([], [dict(stream, sink=4)], [stream, stream]):
            with self.subTest(streams=streams), \
                    patch.dict(query.__globals__, audio_call=Mock(side_effect=[[sink], streams])), \
                    self.assertRaises(ValueError):
                query(speaker, 70)

    def test_unsupported_combinations_are_rejected_before_startup(self):
        installed = ['--installed-bundle', 'store', 'sealed']
        for options, expected in (
            (['--direct-desktop'], 'requires an installed bundle'),
            ([*installed, '--direct-desktop', '--bundled-orca', '--graphics-fault'], 'requires X11 manual reconnect'),
            ([*installed, '--firefox-executable', 'unused'], 'require --bundled-orca'),
        ):
            errors = io.StringIO()
            with self.subTest(options=options), patch.object(sys, 'argv', ['verify', *options]), \
                    patch.dict(AUDIO['main'].__globals__, sync_playwright=None), redirect_stderr(errors), \
                    self.assertRaises(SystemExit) as raised:
                AUDIO['main']()
            self.assertEqual(raised.exception.code, 2)
            self.assertIn(expected, errors.getvalue())


if __name__ == '__main__':
    unittest.main()
