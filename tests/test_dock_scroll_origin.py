from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
dock_drag_origin = runpy.run_path(str(SCRIPTS / 'verify-dock-scroll.py'))['dock_drag_origin']

initial_dock_size = runpy.run_path(str(SCRIPTS / 'verify-dock-overflow.py'))['initial_dock_size']


class InitialDockSizeTests(unittest.TestCase):
    def test_first_layout_uses_only_the_named_surface_and_keeps_a_zero_size(self):
        trace = """xdg_toplevel@41.set_title("Luma Menu Bar")
xdg_toplevel@41.configure(1280, 28, array[0])
xdg_toplevel@45.set_title("Luma")
xdg_toplevel@45.configure_bounds(0, 0)
xdg_toplevel@41.configure(1280, 28, array[0])
xdg_toplevel@45.configure(0, 0, array[0])
xdg_toplevel@45.configure(901, 90, array[0])"""
        self.assertEqual(initial_dock_size(trace), (0, 0))
        self.assertEqual(initial_dock_size(trace.replace('45.configure(0, 0,', '45.configure(755, 90,')), (755, 90))

    def test_other_panels_cannot_supply_the_initial_size(self):
        other = 'xdg_toplevel@45.configure(901, 90, array[0])'
        for title in ('Luma Menu Bar', 'Luma'):
            with self.assertRaises(AssertionError):
                initial_dock_size(f'xdg_toplevel@4.set_title("{title}")\n' + other)


def bottom_dock(position):
    def box(x, y, width, height, visible=True):
        return dict(x=x, y=y, width=width, height=height, visible=visible, enabled=True)

    # Six applications on a 552 px output. The last three have reorder grips.
    buttons = []
    for i in range(6):
        x = 57 + 50 * i - position
        buttons.append(dict(key=f'application:{i + 1}', geometry=box(x, 0, 44, 70),
                            pin_grip=box(x, 18, 9, 34, i >= 3)))
    return dict(dock_area=box(57, 0, 194, 70), dock_buttons=buttons,
                dock_scroll=dict(position=position, thumb=box(94, 70, 128, 6), track=box(57, 70, 194, 6)))


class DockDragOriginTests(unittest.TestCase):
    def test_reverse_drag_avoids_notes_grip_at_viewport_center(self):
        for direction in (-1, 1):
            origin = dock_drag_origin(bottom_dock(56), direction)
            self.assertEqual(origin['y'], 35)
            self.assertFalse(151 <= origin['x'] < 160)
            self.assertEqual(origin['end_x'] - origin['x'], direction * 84)
            self.assertTrue(57 <= origin['end_x'] < 251)

    def test_retains_clear_center_after_longer_scroll(self):
        self.assertEqual(dock_drag_origin(bottom_dock(63), 1)['x'], 154)

    def test_rejects_blocked_or_short_path(self):
        ui = bottom_dock(56)
        ui['dock_scroll']['track'] = ui['dock_area']
        with self.assertRaises(AssertionError):
            dock_drag_origin(ui, 1)
        ui = bottom_dock(56)
        ui['dock_area']['width'] = 84
        with self.assertRaises(AssertionError):
            dock_drag_origin(ui, -1)
