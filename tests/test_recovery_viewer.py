"""Checks for receiving-side panel probes and browser input retirement."""
import base64
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from validation_recovery_viewer import RecoveryViewer, panel_colors
    from validation_remote import ViewerInput

DARK, WHITE = (19, 36, 62), (250, 251, 250)
WARM, COOL, VIOLET = (246, 106, 23), (42, 110, 213), (183, 111, 209)
GRID = [WARM, COOL, VIOLET]


def rows(colors, height):
    return [[color]*2*height + [DARK]*25*height for color in colors]


def encode(band):
    return base64.b64encode(bytes(channel for p in band for channel in (*p, 255))).decode()


class PanelTests(unittest.TestCase):
    def test_old_or_partially_removed_panels_never_count_as_an_intermediate_frame(self):
        for height in (1, 7):
            grid = rows(GRID, height)
            blank = rows([DARK]*3, height)
            self.assertTrue(panel_colors(WHITE, grid))
            self.assertFalse(panel_colors(WHITE, grid, removed=True))
            self.assertTrue(panel_colors(None, blank, removed=True))
            self.assertIsNone(panel_colors(None, blank))
            for header, bands in ((WHITE, blank), (None, grid)):
                self.assertFalse(panel_colors(header, bands, removed=True))
                self.assertIsNone(panel_colors(header, bands))

    def test_separate_grid_rows_and_sufficient_color_samples_are_required(self):
        for height in (1, 7):
            self.assertIsNone(panel_colors(WHITE, rows(GRID[::-1], height)))
            for index in range(3):
                grid = rows(GRID, height)
                grid[index][0] = DARK
                self.assertIsNone(panel_colors(WHITE, grid))
        with self.assertRaises(AssertionError):
            panel_colors(WHITE, [[], [], []])

    def test_transparent_menu_bar_requires_both_the_light_mark_and_dark_neighbors(self):
        viewer = RecoveryViewer.__new__(RecoveryViewer)
        viewer.canvas = Mock()
        roots = dict(menu_bar=dict(x=0, y=0))
        ui = dict(top_panel=dict(system_button=dict(x=0, y=0, width=44, height=28, visible=True)))
        grid = rows(GRID, 7)
        for icon, expected in (([DARK]*44, None), ([WHITE]*44, None), ([DARK]*38 + [WHITE]*6, WHITE)):
            viewer.canvas.evaluate.return_value = [encode(icon), *map(encode, grid)]
            self.assertEqual(viewer.panel_rows(roots, ui, (610, 756)), (expected, grid))
        viewer.canvas.evaluate.return_value[0] = base64.b64encode(bytes(44*4)).decode()
        with self.assertRaises(AssertionError):
            viewer.panel_rows(roots, ui, (610, 756))


class ViewerTests(unittest.TestCase):
    def test_updated_layout_from_the_same_shell_can_move_the_launcher(self):
        viewer = Mock(run=Path("viewer-test"))
        roots = dict(menu_bar=dict(x=0, y=0, width=1200), dock=dict(x=80, y=710))
        button = dict(x=12, y=2, width=48, height=68)

        def ui(x):
            return dict(switcher_ui=dict(buttons=dict(launcher=dict(button, x=x))))

        viewer.panel_rows.side_effect = [(WHITE, rows([DARK]*3, 7)), (WHITE, rows(GRID, 7))]
        with patch('validation_recovery_viewer.presented_shell', return_value=({}, roots, ui(112), 5)):
            pixels = RecoveryViewer.replacement_pixels(viewer, Mock(), 4, 5, roots, ui(12))
        self.assertEqual(pixels['Dock'], COOL)
        self.assertEqual([c.args[2] for c in viewer.panel_rows.call_args_list], [(116, 746), (216, 746)])
        viewer.panel_rows.side_effect = [(WHITE, rows([DARK]*3, 7))]
        with patch('validation_recovery_viewer.presented_shell', return_value=({}, roots, ui(112), 6)):
            with self.assertRaises(AssertionError):
                RecoveryViewer.replacement_pixels(viewer, Mock(), 4, 5, roots, ui(12))

    def test_retirement_confirms_the_same_owner_and_terminal_without_recording_the_lease(self):
        viewer, control = Mock(), Mock()
        viewer.lease, viewer.terminal_count = 'test', 2
        viewer.connection = dict(owner_generation=1, lease_generation=3)
        retired = dict(viewer.connection, browser_lease='test', phase='fenced', terminal_count=3,
                       allows_input=False, expected_terminal=3)
        control.request.return_value = dict(remote_input=retired)
        self.assertEqual(RecoveryViewer.close(viewer, control),
                         dict(phase='fenced', terminal_count=3, allows_input=False))
        for name, value in (('allows_input', True), ('browser_lease', 'different'), ('expected_terminal', 2),
                            ('owner_generation', 2), ('lease_generation', 4)):
            with self.subTest(name=name), patch.dict(retired, {name: value}), self.assertRaises(AssertionError):
                RecoveryViewer.close(viewer, control)

    def test_menu_click_drag_and_text_include_release_edges(self):
        page = Mock()
        send = ViewerInput(page).input
        send('keydown', 'Shift_L', 'click', 3, 'keyup', 'Shift_L', 'key', 'Menu')
        page.keyboard.down.assert_called_once_with('Shift')
        page.keyboard.up.assert_called_once_with('Shift')
        page.keyboard.press.assert_called_once_with('ContextMenu')
        page.mouse.down.assert_called_once_with(button='right')
        page.mouse.up.assert_called_once_with(button='right')
        send('mousedown', 1)
        self.assertEqual(page.mouse.up.call_count, 1)
        send('mouseup', 1)
        page.mouse.up.assert_called_with(button='left')
        page.keyboard.reset_mock()
        send('type', '--clearmodifiers', 'ab', 'type', '--clearmodifiers', '--', '-1')
        self.assertEqual([c.args[0] for c in page.keyboard.press.call_args_list], list('ab-1'))
