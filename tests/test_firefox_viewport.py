"""An X11 resize may complete before Firefox reports the new CSS viewport."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    DRIVER = runpy.run_path(str(SCRIPTS/'verify-remote-dual-output.py'))
    FirefoxViewport = DRIVER['FirefoxViewport']


class FirefoxViewportTests(unittest.TestCase):
    def viewport(self, samples, scale=2, outer=(1364, 820)):
        view = FirefoxViewport.__new__(FirefoxViewport)
        view.page = Mock()
        view.page.evaluate.return_value = scale
        view.window = 'test'
        view.viewport_size = Mock(side_effect=[dict(css=size, visual=size) for size in samples])
        view.xdotool = Mock(return_value=f'WIDTH={outer[0]}\nHEIGHT={outer[1]}')
        return view

    def resizes(self, view):
        return [call.args[-2:] for call in view.xdotool.call_args_list if call.args[0] == 'windowsize']

    def test_late_layout_does_not_apply_the_native_delta_twice(self):
        for late in ([682, 360], [682, 740], [1400, 360]):
            with self.subTest(late=late), patch('validation.time') as clock:
                clock.monotonic.side_effect = [0, 1, 2]
                view = self.viewport([[682, 360], late, [1400, 740]])
                view(1400, 740, 2)
                self.assertEqual(self.resizes(view), [(2800, 1580)])
                self.assertEqual(view.attempts[0]['stale'], 1)

    def test_stalled_layout_fails_without_another_resize(self):
        view = self.viewport([[682, 360]]*4)
        with patch('validation.time') as clock:
            clock.monotonic.side_effect = [0, 1, 4]
            with self.assertRaisesRegex(AssertionError, 'Firefox layout'):
                view(1400, 740, 2)
        self.assertEqual(self.resizes(view), [(2800, 1580)])

    def test_one_css_pixel_correction_survives_fractional_zoom(self):
        # Neither the X11 geometry nor the DOM moved on the first 1 px request.
        view = self.viewport([[1280, 720], [1280, 720], [1281, 720]], scale=1.25, outer=(1600, 1000))
        view(1281, 720, 1.25)
        self.assertEqual(self.resizes(view), [(1601, 1000)]*2)
        stuck = self.viewport([[1280, 720]]*4, scale=1.25, outer=(1600, 1000))
        with self.assertRaisesRegex(AssertionError, 'differs from'):
            stuck(1281, 720, 1.25)

    def test_native_zoom_and_size_are_one_dispatch_before_waiting_for_layout(self):
        # A 1920 × 1060 content area at 2x passes through 2560 × 1413
        # at 1.5x and 3072 × 1696 at 1.25x if X11 is still 3840 × 2205.
        view = self.viewport([[1920, 1060], [2560, 1413], [3072, 1696], [1532, 760]],
                             outer=(3840, 2205))
        view.page.evaluate.side_effect = [2, 1.5, 1.25]
        requests = []

        def record(*args):
            if args[0] == 'key':
                requests.append((args, view.page.evaluate.call_count, view.viewport_size.call_count))
            return 'WIDTH=3840\nHEIGHT=2205'

        view.xdotool.side_effect = record
        view(1532, 760, 1.25)
        self.assertEqual(requests, [(('key', '--clearmodifiers', 'ctrl+minus', 'ctrl+minus',
                                     'windowsize', '--sync', 'test', 1915, 1035), 1, 1)])
        self.assertEqual(len(view.attempts), 1)
        self.assertEqual(view.attempts[0]['stale'], 2)
        canvas = view.page.evaluate_handle.return_value
        view.page.locator.assert_called_once_with('#display-options:visible, #fit:visible')
        view.page.locator.return_value.first.focus.assert_called_once_with()
        canvas.evaluate.assert_called_once()
        canvas.dispose.assert_called_once()

    def test_zoom_without_a_native_size_change_does_not_wait_for_x11(self):
        view = self.viewport([[1920, 1060], [3072, 1696]], outer=(3840, 2205))
        view.page.evaluate.side_effect = [2, 1.25]
        view(3072, 1696, 1.25)
        self.assertEqual(view.xdotool.call_args.args, ('key', '--clearmodifiers', 'ctrl+minus', 'ctrl+minus'))

    def test_fractional_native_chrome_in_a_zoom_change(self):
        view = self.viewport([[1408, 650], [1532, 760]], outer=(1760, 897))
        view.viewport_size.side_effect = [
            dict(css=[1408, 650], visual=[1408, 649.5999755859375]),
            dict(css=[1532, 760], visual=[1532, 760])]
        view.page.evaluate.side_effect = [1.25, 2]
        view(1532, 760, 2)
        self.assertEqual(view.xdotool.call_args.args[-2:], (3064, 1605))

    def test_unsettled_intermediate_zoom_fails_without_a_second_large_resize(self):
        view = self.viewport([[1920, 1060], [3072, 1696], [3072, 1696]], outer=(3840, 2205))
        view.page.evaluate.side_effect = [2, 1.25]
        with patch('validation.time') as clock:
            clock.monotonic.side_effect = [0, 1, 2, 3, 6]
            with self.assertRaisesRegex(AssertionError, 'Firefox layout'):
                view(1532, 760, 1.25)
        self.assertEqual(len(view.attempts), 1)

    def test_churn_rejects_an_intermediate_configuration_even_when_final_pixels_match(self):
        churn = DRIVER['exercise_churn']
        desk = Mock()
        desk.state.return_value = dict(output_canvas=dict(configuration_id=10), outputs=[{}, dict(rotation=90)])
        desk.page.evaluate.side_effect = [2, [1532, 760, 1.25]]
        desk.page.locator.return_value.bounding_box.return_value = dict(width=1532, height=660)
        canvas = dict(configuration_id=12, presented_configuration_id=12, physical_width=1915, physical_height=825)
        output = dict(x=0, y=0, width=766, height=660)
        result = dict(requested_churn_cycles=1)
        with patch.dict(churn.__globals__, wait_mode=Mock(return_value=(canvas, output, output))):
            with self.assertRaisesRegex(AssertionError, 'viewport configuration 10 -> 12'):
                churn(desk, None, Mock(), ['lease'], 1.25, None, result)
        self.assertEqual(result['churn_cycles'], [])
        self.assertEqual(result['last_churn_attempt']['presented_configuration_id'], 12)


class ChurnDockTests(unittest.TestCase):
    def test_artwork_requires_both_sides_of_the_binding_and_paper_at_the_hit_point(self):
        desk = Mock()
        gold, paper, empty = (255, 190, 21), (250, 250, 250), (36, 74, 127)
        for scale in (1, 1.25, 1.5, 2):
            top = round(100 - 12*scale)
            line = [[i, gold, gold] for i in range(top, top+round(5*scale))]
            below = [[i, paper, paper] for i in range(95, 106)]
            desk.canvas.evaluate.return_value = line + below
            self.assertTrue(DRIVER['notes_artwork'](desk, 150, 100, scale))
            for missing in (below, line, [[i, gold, empty] for i, *_ in line] + below,
                            line + [[i+50, paper, paper] for i, *_ in below]):
                desk.canvas.evaluate.return_value = missing
                self.assertIsNone(DRIVER['notes_artwork'](desk, 150, 100, scale))

    def test_churn_click_uses_browser_mapping_and_requires_the_same_window_and_output(self):
        activate = DRIVER['click_notes_pin']
        note = dict(id=5, pid=55, window_generation='2', app_id='org.luma.Probe', role='application')
        desk = Mock()
        desk.point.return_value = (42, 48)
        desk.window.return_value = dict(note, active=True)
        canvas = dict(configuration_id=17, presented_configuration_id=17, scale=2)
        active = dict(id=4, active=True, app_id='org.luma.OutputProbe', role='application')
        desk.state.return_value = dict(output_canvas=canvas, windows=[active])

        def input_event(control, run, target, click):
            self.assertEqual(target, 5)
            click('mousemove', 87, 94, 'click', 1)
            return dict(clicks=1, drags=[])

        with patch.dict(activate.__globals__, activate_window=input_event, notes_artwork=Mock(return_value=True)):
            result = {}
            activate(desk, note, 17, result)
            desk.point.assert_called_once_with(87, 94)
            desk.mouse_click.assert_called_once_with(42, 48)
            self.assertEqual(result['activated'], 5)
            for mutation in (dict(active=False), dict(window_generation='3'), dict(pid=56)):
                desk.window.return_value = {**note, 'active': True, **mutation}
                with self.assertRaises(AssertionError):
                    activate(desk, note, 17, {})
            desk.mouse_click.reset_mock()
            canvas['presented_configuration_id'] = 16
            with self.assertRaises(AssertionError):
                activate(desk, note, 17, {})
            desk.mouse_click.assert_not_called()


class ChurnTextTests(unittest.TestCase):
    def test_detects_lost_or_extra_ink_and_subtle_edge_changes(self):
        from PIL import Image
        compare = DRIVER['text_difference']
        source = Image.frombytes('RGB', (3, 1), bytes([0, 0, 0, 255, 255, 255, 130, 130, 130]))
        decoded = Image.frombytes('RGB', (3, 1), bytes([255, 255, 255, 0, 0, 0, 130, 130, 131]))
        self.assertEqual(compare(source, source)['different_pixels'], 0)
        self.assertEqual(compare(source, decoded), dict(ink=1, lost_ink=1, added_ink=1,
                                                        different_pixels=3, max_channel_error=255))
        with self.assertRaisesRegex(AssertionError, 'no text'):
            compare(Image.new('RGB', (3, 1), 'white'), decoded)

    def test_checks_native_density_and_both_settled_samples(self):
        import base64
        from tempfile import TemporaryDirectory
        from PIL import Image
        compare = DRIVER['check_static_text']
        for scale in (1, 2):
            with self.subTest(scale=scale), TemporaryDirectory() as directory:
                report = Path(directory)/'probe.json'
                source = Image.new('RGB', (210*scale, 32*scale), 'black')
                source.save(Path(directory)/f'probe-text-{scale}x.png')
                data = dict(width=1400*scale, height=600*scale, css=[1400, 600], dpr=scale,
                            pixels=base64.b64encode(source.convert('RGBA').tobytes()))
                canvas = dict(scale=scale, physical_width=data['width'], physical_height=data['height'])
                right = dict(scale=scale, rotation=0, width=700, height=600)
                qt = dict(fullscreen=True, dpr=scale, surface_size=[700, 600], content_origin=[0, 0])
                desk = Mock()
                read = compare.__globals__['helpers']
                with patch.object(read, 'read', return_value=qt):
                    desk.canvas.evaluate.side_effect = [data, data]
                    row = {}
                    compare(desk, report, canvas, right, row)
                    self.assertEqual(row['region'], [920*scale, 180*scale, *source.size])
                    self.assertEqual(row['source_sha256'], row['decoded_sha256'])
                    altered = dict(data, pixels=base64.b64encode(bytes([255])*4*source.width*source.height))
                    for invalid in (altered, dict(data, css=[1399, 600])):
                        desk.canvas.evaluate.side_effect = [data, invalid]
                        with self.assertRaises(AssertionError):
                            compare(desk, report, canvas, right, {})
