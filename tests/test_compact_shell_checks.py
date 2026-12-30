from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
dock = runpy.run_path(str(SCRIPTS / 'verify-dock-scroll.py'))
menu_height_bounds = runpy.run_path(str(SCRIPTS / 'verify-overview-menu.py'))['menu_height_bounds']


class CompactToolsTests(unittest.TestCase):
    def test_both_tools_must_fit_in_the_current_buffer(self):
        frame = dict(width=288, height=56)
        left = dict(x=149, y=2, width=24, height=52, visible=True, enabled=True)
        right = dict(left, x=175)
        layout = dict(dock_width=288, dock_height=56, buttons=dict(apps=left, windows=right))
        ready = dock['compact_tools_ready']
        self.assertTrue(ready(layout, frame))
        self.assertFalse(ready(dict(layout, dock_width=768), frame))
        for change in [dict(x=172), dict(y=3), dict(x=265), dict(height=55), dict(width=23),
                       dict(visible=False), dict(enabled=False)]:
            with self.subTest(change=change):
                buttons = dict(apps=left, windows=dict(right, **change))
                self.assertFalse(ready(dict(layout, buttons=buttons), frame))


class BrowserLabelTests(unittest.TestCase):
    def test_window_title_and_application_identity_remain_independent(self):
        window = dict(id=42, application=7, title='Luma Chromium | <b>Tag</b>')
        for name in ('Browser', None):
            with self.subTest(catalog_name=name):
                label = name or window['title']
                row = dict(application_id=7, name=label, desktop_id=None, pin_id=None, external_browser=bool(name))
                button = dict(key='application:2', name='Activate ' + label)
                current = dict(window, active=True)
                app = dict(key=button['key'], application=7)
                snapshot = dict(top_panel=dict(name=label), dock_applications=[row], state=dict(windows=[current]),
                                switcher_ui=dict(dock_controls=[button], dock_buttons=[app]))

                def read():
                    return dock['chromium_labels'](snapshot, window, name, 'application:2')

                self.assertEqual(read()['label'], label)
                for target, key, replacement in (
                        (current, 'title', 'Luma Chromium Probe'), (current, 'active', False), (app, 'application', 8),
                        (row, 'desktop_id', 'chromium.desktop'), (row, 'pin_id', 'claimed'),
                        (row, 'application_id', 8), (row, 'external_browser', not bool(name)),
                        (button, 'key', 'application:3'), (button, 'name', 'Activate stale'),
                        (snapshot['top_panel'], 'name', 'stale')):
                    saved = target[key]
                    target[key] = replacement
                    self.assertIsNone(read())
                    target[key] = saved


class MenuSizeTests(unittest.TestCase):
    def test_clipped_popup_must_expand_when_the_output_grows(self):
        box = dict(x=248, y=28, width=360)
        rows = [dict(geometry=dict(y=y, height=28), visible=y >= 28) for y in (-69, 258)]
        bar = dict(x=90, y=298, width=720)
        self.assertEqual(menu_height_bounds(380, box, bar, rows, 6), (264, 264))
        self.assertEqual(menu_height_bounds(380, box, dict(bar, y=310), rows, 6), (276, 276))
        self.assertEqual(menu_height_bounds(660, box, dict(bar, y=578), rows, 6), (355, 480))
        # The last row can already be visible in the 364px pre-resize frame.
        self.assertEqual(menu_height_bounds(480, box, dict(bar, y=398), rows, 6, vertical_padding=12), (364, 364))
        self.assertEqual(menu_height_bounds(560, box, dict(bar, y=478), rows, 6, vertical_padding=12), (367, 444))

    def test_only_an_overlapping_dock_limits_the_popup(self):
        rows = [dict(geometry=dict(y=34, height=340))]
        bar = dict(x=360, y=298, width=90)
        self.assertEqual(menu_height_bounds(380, dict(x=0, y=28, width=360), bar, rows, 6), (332, 332))
        self.assertEqual(menu_height_bounds(380, dict(x=1, y=28, width=360), bar, rows, 6), (264, 264))
