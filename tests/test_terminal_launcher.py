"""Offline routing checks for the terminal Launcher verifier."""
from contextlib import nullcontext, redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, sentinel

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    TERMINAL = runpy.run_path(str(SCRIPTS/'verify-terminal-launcher.py'))


class TerminalLauncherTests(unittest.TestCase):
    def test_direct_and_socket_input_are_exclusive(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            TERMINAL['main'](['--direct-desktop', '--remote-input'])
        self.assertEqual(stopped.exception.code, 2)

    def test_one_desktop_drives_the_same_exercise_in_each_mode(self):
        cases = [
            ([], 'native XTEST', None, ()),
            (['--remote-input'], 'authenticated RFB', sentinel.rfb, ()),
            (['--direct-desktop'], 'Headless HD Chromium', sentinel.hd, ('--direct-desktop', '--remote-fixed-size')),
        ]
        for options, mode, transport, flags in cases:
            with self.subTest(mode=mode):
                session = dict(terminal_backend='vte', qt_build={}, runtime='fixture', compositor_pid=0,
                               compositor_build=dict(sha256=hashlib.sha256(b'fixture').hexdigest()))
                launch = Mock(return_value=nullcontext((SimpleNamespace(returncode=0), session)))
                helpers = Mock(launch=launch)

                def select_input(*args):
                    if args[0].direct_desktop:
                        args[-1]['direct_viewer'] = {}
                    return nullcontext(transport)

                desktop_input = Mock(side_effect=select_input)
                exercise = Mock(return_value={})
                control = Mock(return_value=nullcontext(sentinel.control))
                main = TERMINAL['main']
                with patch.dict(main.__globals__, helpers=helpers, desktop_input=desktop_input,
                                ControlClient=control, exercise=exercise, path_identity=Mock(return_value=None)), \
                        patch.object(Path, 'mkdir'), patch.object(Path, 'read_bytes', return_value=b'fixture'), \
                        patch.object(Path, 'write_text') as output, patch('builtins.print'):
                    main([*options, '--terminal-backend', 'vte'])
                self.assertEqual(launch.call_args.kwargs['extra_args'], ('--terminal-backend', 'vte', *flags))
                self.assertEqual(launch.call_args.kwargs['remote'], '--remote-input' in options)
                desktop_input.assert_called_once()
                self.assertEqual(desktop_input.call_args.args[0].direct_desktop, '--direct-desktop' in options)
                self.assertIs(helpers.Desktop.call_args.args[-1], transport)
                exercise.assert_called_once()
                self.assertEqual(exercise.call_args.kwargs['direct_viewer'], {} if flags else None)
                self.assertIs(exercise.call_args.args[0], helpers.Desktop.return_value)
                result = json.loads(output.call_args.args[0])
                self.assertTrue(result['passed'])
                self.assertEqual(result['input_mode'], mode)
                self.assertEqual('remote/viewer.js' in result['source_sha256'], '--direct-desktop' in options)


class TerminalEchoTests(unittest.TestCase):
    @staticmethod
    def scene(cell=9, line=18, light=False, lengths=(19, 22, 32)):
        from PIL import Image

        background, ink = ('white', 'black') if light else ('black', 'white')
        image = Image.new('RGB', (40 * cell, 10 * line), background)
        image.paste(ink, (0, 0, image.width, line))
        for row, length in enumerate(lengths, start=3):
            for column in range(1, length + 1):
                image.paste(ink, (column * cell, row * line, (column + 1) * cell - 1, row * line + line // 2))
        image.paste(ink, (cell, 6 * line, 2 * cell, 7 * line))
        return image

    def test_observe_reply_without_fixed_theme_or_resolution(self):
        for cell, line, light in ((9, 18, False), (6, 13, True), (12, 24, True)):
            with self.subTest(cell=cell, line=line, light=light):
                image = self.scene(cell, line, light)
                self.assertTrue(TERMINAL['echo_lines'](image, cell * 1.03, line * 1.12))

    def test_stale_blank_or_only_local_echo_is_not_a_response(self):
        for lengths in ((), (19,), (19, 22), (19, 22, 22), (19, 22, 28), (19, 32, 22)):
            with self.subTest(lengths=lengths):
                self.assertIsNone(TERMINAL['echo_lines'](self.scene(lengths=lengths), 9, 18))

    def test_match_the_presented_window_before_and_after_the_sample(self):
        import base64
        from unittest.mock import MagicMock

        observe = TERMINAL['observe_terminal_echo']
        original = dict(id=3, pid=8, client_generation='1', window_generation='3', active=True,
                        layout_pending=False, x=50, y=60, width=900, height=540,
                        presentation=dict(x=7, y=21, width=720, height=360))
        desk = Mock(run=MagicMock())
        desk.control.request.return_value = {'presented_windows': [3]}
        body = io.BytesIO()
        self.scene().save(body, format='PNG')
        desk.remote.canvas.evaluate.return_value = base64.b64encode(body.getvalue())
        desk.window.return_value = original
        with patch.dict(observe.__globals__, wait=lambda check, *_: check()):
            proof = observe(desk, original, [80, 20])
            self.assertEqual(proof['area'], [7, 21, 360, 180])
            self.assertEqual(proof['sha256'], hashlib.sha256(body.getvalue()).hexdigest())
            for changes in (dict(client_generation='2'), dict(active=False), dict(layout_pending=True),
                            dict(presentation=None)):
                desk.window.side_effect = [original, dict(original, **changes)]
                self.assertIsNone(observe(desk, original, [80, 20]))
        desk.remote.check.assert_called_once_with(desk.control)

    def test_failure_keeps_the_first_error_and_attempts_a_canvas_capture(self):
        observe = TERMINAL['observe_terminal_echo']
        desk = Mock(run=Path('session'))
        desk.remote.canvas.screenshot.side_effect = RuntimeError('fixture detached')
        with patch.dict(observe.__globals__, wait=Mock(side_effect=AssertionError('no terminal response'))):
            with self.assertRaisesRegex(AssertionError, 'no terminal response'):
                observe(desk, {}, [88, 26])
        desk.remote.canvas.screenshot.assert_called_once_with(path=desk.run/'terminal-echo-timeout.png', timeout=2000)


class TerminalChooserTests(unittest.TestCase):
    def test_wait_for_the_focused_row_and_its_own_action_layout(self):
        ready = TERMINAL['open_with_ready']
        window = dict(active=True, mapped=True, layout_pending=False, width=600, height=305)
        button = dict(x=500, y=257, width=84, height=32, enabled=True)
        row = dict(x=16, y=171, width=568, height=36, index=0, focused=True, in_view=True)
        ui = dict(request='current', visible=True, list_focused=True, open=button, handlers=[])
        view = dict(request='current', busy=False, selected=0, handlers=[{}], ui=ui)
        self.assertFalse(ready(view, window))
        window['height'] += row['height']
        ui['handlers'] = [row]
        self.assertFalse(ready(view, window))
        button['y'] += row['height']
        self.assertTrue(ready(view, window))
        for obj, changes in ((row, dict(focused=False)), (row, dict(in_view=False)),
                             (window, dict(active=False)), (window, dict(layout_pending=True)),
                             (view, dict(busy=True)), (ui, dict(request='other')), (ui, dict(list_focused=False)),
                             (button, dict(enabled=False)), (button, dict(y=300))):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertFalse(ready(view, window))
        # A focused first row can be visible before the second delegate changes the layout.
        view['handlers'].append({})
        self.assertFalse(ready(view, window))
        window['height'] += row['height']
        button['y'] += row['height']
        ui['handlers'].append(dict(row, y=207, index=1, focused=False))
        self.assertTrue(ready(view, window))


if __name__ == '__main__':
    unittest.main()
