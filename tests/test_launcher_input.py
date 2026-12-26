from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    hover = runpy.run_path(str(SCRIPTS / 'verify-window-state-withdrawal.py'))['hover_launcher']
    display = runpy.run_path(str(SCRIPTS / 'verify-display-settings.py'))
    snapshot = display['launcher_snapshot']


def presented(x, width, hovered):
    dock = dict(id=3, x=x, y=718, width=width, height=76, geometry_offset=dict(x=0, y=0))
    button = dict(x=8, y=11, width=55, height=54, visible=True, enabled=True)
    ui = dict(active=False, buttons=dict(launcher=button), dock_width=456, dock_height=76,
              launcher_hovered=hovered)
    return {}, dict(dock=dock), dict(switcher_ui=ui, state=dict(outputs=[dict(scale=1)])), 1


class LauncherInputTest(unittest.TestCase):
    def test_display_cleanup_tracks_both_files_even_when_the_number_is_reused(self):
        retired = display['display_retired']
        self.assertFalse(retired({})[0])
        with TemporaryDirectory() as directory:
            paths = [Path(directory)/name for name in ('X123', '.X123-lock')]
            for path in paths:
                path.touch()
            with display['pin_paths'](paths) as pinned:
                self.assertFalse(retired(pinned)[0])
                paths[0].unlink()
                self.assertFalse(retired(pinned)[0])
                paths[1].unlink()
                self.assertTrue(retired(pinned)[0])
                for path in paths:
                    path.write_text('other session')
                passed, identities = retired(pinned)
                self.assertTrue(passed)
                self.assertFalse(retired(pinned, count=2)[0])
                for path in paths:
                    self.assertNotEqual(identities[str(path)]['after'], pinned[path])
                    self.assertEqual(path.read_text(), 'other session')

    def test_host_and_xwayland_must_both_release_their_original_display(self):
        retired = display['display_retired']
        with TemporaryDirectory() as directory:
            paths = [Path(directory)/name for name in ('X45', '.X45-lock', 'X46', '.X46-lock')]
            for path in paths:
                path.touch()
            with display['pin_paths'](paths) as pinned:
                for path in paths:
                    self.assertFalse(retired(pinned, count=2)[0])
                    path.unlink()
                    path.touch()
                self.assertTrue(retired(pinned, count=2)[0])

    def test_recenter_after_motion_requires_hover_on_the_new_dock(self):
        observations = Mock(side_effect=[presented(380, 520, True), presented(380, 456, False),
                                         presented(412, 456, True), presented(412, 456, False),
                                         presented(412, 456, True), presented(412, 456, True)])
        control = Mock()
        control.request.side_effect = [dict(pointer_window=1), dict(pointer_window=3)]
        inputs, evidence = [], {}
        with patch.dict(hover.__globals__, presented_shell=observations):
            hover(control, None, lambda *args: inputs.append(args), evidence)
        self.assertEqual(observations.call_count, 6)
        self.assertEqual(inputs, [('mousemove', 416, 756), ('mousemove', 448, 756)])
        self.assertTrue(evidence['hovered'])

    def test_uses_the_pointer_position_in_physical_pixels(self):
        panel = presented(412, 456, True)
        panel[1]['dock']['geometry_offset'].update(x=2, y=4)
        panel[2]['state']['outputs'][0]['scale'] = 2.0
        control, send = Mock(), Mock()
        control.request.return_value = dict(pointer_window=3)
        with patch.dict(hover.__globals__, presented_shell=lambda *_: panel):
            hover(control, None, send, {})
        send.assert_called_once_with('mousemove', 891, 1504)

    def test_query_can_match_before_the_result_item_exists(self):
        ui = dict(catalog_popup_native_focused=True,
                  catalog_actions=dict(search_focused=True, confirmation_stage='no_result'))
        observed = snapshot(dict(catalog_query='System Settings', switcher_ui=ui))
        self.assertEqual(observed['confirmation_stage'], 'no_result')
        self.assertIsNone(observed['selected'])
        self.assertTrue(observed['search_focus'])
