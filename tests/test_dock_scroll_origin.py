from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
dock_drag_origin = runpy.run_path(str(SCRIPTS / 'verify-dock-scroll.py'))['dock_drag_origin']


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
