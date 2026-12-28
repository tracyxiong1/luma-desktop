"""Keep the same file drag exercise and retire the held browser gesture before reconnecting."""
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr
import io
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from validation_remote import HDViewer, ViewerInput
    DRAG = runpy.run_path(str(SCRIPTS/'verify-file-drag.py'))


class DragInputTests(unittest.TestCase):
    def test_drag_waits_keep_the_same_button_down_across_scaled_moves(self):
        page = Mock()
        viewer = ViewerInput(page)
        viewer.canvas.evaluate.return_value = [7, 20, .5, .5]
        page.reset_mock()
        viewer.input('mousemove', 100, 200, 'mousedown', 1, 'sleep', .06, 'mousemove', 150, 200,
                     'sleep', .08, 'mouseup', 1)
        edges = [c for c in page.mock_calls if c[0].startswith(('mouse.', 'wait_for_timeout'))]
        self.assertEqual(edges, [
            call.mouse.move(57, 120), call.mouse.down(button='left'), call.wait_for_timeout(60),
            call.mouse.move(82, 120), call.wait_for_timeout(80), call.mouse.up(button='left')])

    def test_another_hd_viewer_must_negotiate_tight_in_its_own_log_range(self):
        browser = Mock(children=[SimpleNamespace(pid=0)], env={'DISPLAY': ':fixture'})
        modules = {
            'browser_fixture': SimpleNamespace(BrowserFixture=Mock(return_value=browser)),
            'playwright.sync_api': SimpleNamespace(sync_playwright=lambda: nullcontext()),
            'remote_measurement': SimpleNamespace(link_mode=lambda _: 'hd', check_capture=Mock(),
                                                   ViewerMeasurement=Mock()),
        }
        control = Mock()
        control.request.return_value = dict(render_backend=dict(kind='headless'),
                                           remote_input=dict(terminal_count=1, browser_lease='test'))
        real_open = Path.open

        def fixture_open(path, *args, **kwargs):
            if path == Path('/proc/0/exe'):
                return io.BytesIO(b'fixture')
            return real_open(path, *args, **kwargs)

        def wait(check, reason):
            assert check(), reason

        with TemporaryDirectory() as temp, patch.dict(sys.modules, modules), patch.object(Path, 'open', fixture_open), \
                patch.dict(HDViewer.__init__.__globals__, wait=wait):
            run = Path(temp)
            (run/'remote-url').write_text('fixture')
            log = run/'remote-exporter-1.log'
            log.write_bytes(b'Using tight encoding for client old\n')
            for line, accepted in [(b'', False), (b'Using hextile encoding for client new', False),
                                   (b'Using tight encoding for client new', True),
                                   (b'Switching to tight Encoding for client new', True)]:
                def on_open(_):
                    with log.open('ab') as stream:
                        stream.write(line + b'\n')
                browser.page.goto.side_effect = on_open
                outcome = nullcontext() if accepted else self.assertRaisesRegex(AssertionError, 'exporter uses tight')
                with self.subTest(line=line), outcome, ExitStack() as stack:
                    HDViewer(stack, run, {}, None, None, control, {})

    def test_conflicting_modes_never_launch(self):
        for extra in ([], ['--tab-drop'], ['--breadcrumb-drop', '--remote-input']):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                DRAG['main'](['--direct-desktop', *extra])
            self.assertEqual(stopped.exception.code, 2)

    def run_case(self, options, *, held=None, cleared=None, next_viewer=None, observed=False):
        direct, remote = '--direct-desktop' in options, '--remote-input' in options
        crumb = '--breadcrumb-drop' in options
        self.events = []
        session = dict(runtime='fixture', compositor_build=dict(sha256='fixture'))
        helpers = Mock(launch=Mock(return_value=nullcontext((None, session))))
        helpers.Desktop.side_effect = lambda *args: SimpleNamespace(remote=args[-1])
        control = Mock()
        pressed = dict(pointer_grabbed=True, pointer_buttons_pressed=1, keyboard_pressed_count=int(crumb))
        empty = dict(pointer_grabbed=False, pointer_buttons_pressed=0, pointer_internal_pressed_count=0,
                     keyboard_pressed_count=0, keyboard_forwarded_pressed_count=0,
                     keyboard_modifiers=dict(serialized=dict(depressed=0)))
        control.request.side_effect = [dict(pressed, **(held or {})), dict(empty, **(cleared or {}))]
        first, second = Mock(), Mock()

        @contextmanager
        def viewer(*args):
            result = args[-1]
            current = first if not self.events else second
            current.lease = 'private-a' if current is first else 'private-b'
            current.terminal_count = 3 if current is first else 4
            current.connection = dict(owner_generation=6, lease_generation=current.terminal_count+1)
            if current is second:
                current.configure_mock(**(next_viewer or {}))
            result['direct_viewer'] = dict(hd_connection=current.connection)
            self.events.append('open')
            try:
                yield current
            finally:
                self.events.append('close')
                result['direct_viewer']['cleanup'] = True

        def exercise(desk, *args, retire, direct, highlight=None):
            if highlight is not None:
                highlight['observed'] = observed
            self.assertEqual(direct, '--direct-desktop' in options)
            self.assertIs(desk.remote, first if remote or direct else None)
            if desk.remote:
                with retire():
                    if direct:
                        self.assertEqual(self.events, ['open', 'close'])
                    else:
                        first.close.assert_called_once_with(control)
                    self.events.append('cancelled')
                self.assertIs(desk.remote, second)

        main = DRAG['main']
        with TemporaryDirectory() as temp, patch.dict(
                main.__globals__, helpers=helpers, ControlClient=Mock(return_value=nullcontext(control)),
                application=Mock(sources=Mock(return_value={})), desktop_input=viewer,
                RemoteInput=Mock(side_effect=[first, second]), exercise=exercise,
                verification_root=lambda _: Path(temp), path_identity=Mock(return_value=None)), patch('builtins.print'):
            main(options)
            output, = Path(temp).glob('file-drag-*/result.json')
            result = json.loads(output.read_text())
        self.assertTrue(result['passed'])
        launch = helpers.launch.call_args.kwargs
        self.assertEqual(launch['remote'], remote)
        self.assertEqual('--direct-desktop' in launch['extra_args'], direct)
        self.assertEqual('--remote-fixed-size' in launch['extra_args'], direct)
        self.assertIn('--with-gtk' if crumb else '--with-x11', launch['extra_args'])
        if direct:
            self.assertTrue(result['held_gesture']['cleared'])
            self.assertTrue(result['retired_viewer']['cleanup'] and result['direct_viewer']['cleanup'])
            self.assertEqual(self.events, ['open', 'close', 'cancelled', 'open', 'close'])
            self.assertNotIn('private-', json.dumps(result))
        else:
            self.assertNotIn('direct_viewer', result)
            if remote:
                second.close.assert_called_once_with(control)
        return result['input_mode']

    def test_original_lanes_and_direct_variants(self):
        for case, original, mode in [
            (['--breadcrumb-drop'], [], 'native XTEST'),
            (['--folder-row', '--xwayland-source', '--assert-x11-drag-icon'], ['--remote-input'], 'authenticated RFB'),
        ]:
            with self.subTest(case=case):
                self.assertEqual(self.run_case([*case, *original]), mode)
                self.assertEqual(self.run_case([*case, '--direct-desktop']), 'Headless HD Chromium')

    def test_outline_is_required_only_on_explicit_hd_checks(self):
        case = ['--breadcrumb-drop', '--check-hd-highlight']
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            DRAG['main'](case)
        case.append('--direct-desktop')
        self.assertEqual(self.run_case(case, observed=True), 'Headless HD Chromium')
        with self.assertRaisesRegex(AssertionError, 'visible HD drop outline'):
            self.run_case(case)
        self.assertEqual(self.events, ['open', 'close', 'cancelled', 'open', 'close'])

    def test_missing_press_or_stuck_input_prevents_admission(self):
        for change in [dict(held=dict(keyboard_pressed_count=0)), dict(held=dict(pointer_grabbed=False)),
                       dict(cleared=dict(pointer_internal_pressed_count=1)),
                       dict(cleared=dict(keyboard_modifiers=dict(serialized=dict(depressed=1))))]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.run_case(['--breadcrumb-drop', '--direct-desktop'], **change)
            self.assertEqual(self.events, ['open', 'close'])

    def test_second_viewer_requires_a_new_lease_under_the_original_owner(self):
        for change in [dict(lease='private-a'), dict(terminal_count=5),
                       dict(connection=dict(owner_generation=7, lease_generation=5)),
                       dict(connection=dict(owner_generation=6, lease_generation=4))]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.run_case(['--breadcrumb-drop', '--direct-desktop'], next_viewer=change)
            self.assertEqual(self.events, ['open', 'close', 'cancelled', 'open', 'close'])


class DragOutlineTests(unittest.TestCase):
    def test_page_sample_checks_render_scale_and_tracks_the_canvas(self):
        from PIL import Image
        viewer = Mock(connection=dict(viewer=dict(width=1280, height=800, dpr=1)))
        box = dict(x=7, y=14, width=1280, height=800)
        viewer.canvas.bounding_box.return_value = box
        image = Image.new('RGB', (8, 24))
        for i in (0, 1, 22, 23):
            image.paste((0, 89, 199), (0, i, 8, i+1))
        contents = io.BytesIO()
        image.save(contents, format='PNG')
        viewer.page.screenshot.return_value = contents.getvalue()
        sample = DRAG['outline_sample']
        args = (viewer, [104, 43, 100, 24], [0x0059c7], {})
        self.assertEqual(sample(*args), [8, 8, 0, 0, 8, 8])
        self.assertEqual(viewer.page.screenshot.call_args.kwargs['clip'], dict(x=123, y=57, width=8, height=24))
        viewer.canvas.bounding_box.return_value = dict(box, y=14.5)
        self.assertEqual(sample(*args), [8, 8, 0, 0, 8, 8])
        self.assertEqual(viewer.page.screenshot.call_args.kwargs['clip']['y'], 58)
        for frames in ([None], [dict(box, width=1152)], [box, dict(box, x=6)]):
            with self.subTest(frames=frames):
                viewer.canvas.bounding_box.side_effect = frames
                self.assertIsNone(sample(*args))

    def test_only_a_new_outline_on_the_same_presented_target_is_observed(self):
        observe = DRAG['observe_hd_highlight']
        flat, edge = [0]*6, [8, 8, 0, 0, 8, 8]
        for crumb in (False, True):
            for before, held, change, observed in [
                (flat, edge, '', True), (edge, edge, '', False), (flat, flat, '', False),
                (flat, [8]*6, '', False), (flat, edge, 'moved', False),
                (flat, edge, 'changed', False), (flat, edge, 'hidden', False),
                (flat, None, '', False), (flat, edge, 'narrow', False),
            ]:
                with self.subTest(crumb=crumb, before=before, held=held, change=change):
                    desk = Mock()
                    frame = dict(id=7, x=100, y=16, client_generation=3, layout_pending=False,
                                 geometry_offset=dict(x=4, y=3))
                    desk.state.return_value = dict(windows=[frame])
                    desk.control.request.return_value = dict(presented_windows=[7])
                    box = dict(x=8, y=30, width=100, height=24)
                    item = dict(geometry=box, depth=4) if crumb else dict(geometry=box, index=2, name='Target')
                    ui = dict(generation=4, crumbs=[item], visibleRows=[item])
                    state = dict(generation=4, ui=ui, busy=False)
                    report = dict(token_colors=[0x0059c7], observed=False)
                    kwargs = dict(depth=4) if crumb else dict(name='Target')

                    def once(check, *_):
                        if not check():
                            raise TimeoutError

                    pixel_sample = Mock(return_value=before)
                    with patch.dict(observe.__globals__, application=Mock(files_state=lambda _: state),
                                    wait=once, outline_sample=pixel_sample):
                        observe(desk, 7, report, 'before', **kwargs)
                        self.assertEqual(pixel_sample.call_args.args[1], [104, 43, 100, 24])
                        item.update(dict(mode='copy') if crumb else dict(dropTarget=True))
                        if change == 'moved':
                            box['x'] += 1
                        if change == 'changed':
                            ui['generation'] = state['generation'] = 5
                        if change == 'hidden':
                            desk.control.request.return_value = dict(presented_windows=[])
                        if change == 'narrow':
                            box['width'] = 32
                        pixel_sample.return_value = held
                        observe(desk, 7, report, 'held', **kwargs)
                    self.assertEqual(report['observed'], observed)
                    self.assertNotIn('Target', json.dumps(report))
