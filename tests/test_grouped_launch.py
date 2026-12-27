"""Each rail entry must open its own pair despite a shared Wayland app ID."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    grouped = runpy.run_path(str(SCRIPTS/'verify-grouped-work.py'))
    launch_pair = grouped['launch_rail_pair']


class GroupedLaunchTests(unittest.TestCase):
    target = 'org.luma.RailProbe1.desktop'

    def state(self, roots=(), **changes):
        windows = [dict(id=i, application=10 if i <= 2 else 11, app_id=grouped['overview']['APP'],
                        mapped=True, visible=True, buffer=True)
                   for i in range(1, 5)]
        windows[-1].update(changes)
        return dict(windows=windows, applications=[
            dict(id=10, desktop_id='org.luma.RailProbe0.desktop', root_window_ids=[1, 2]),
            dict(id=11, desktop_id=self.target, root_window_ids=roots),
        ])

    def test_previous_pair_and_unready_roots_cannot_satisfy_a_new_launch(self):
        desk = Mock()
        desk.state.side_effect = [
            self.state(), self.state([3, 3]), self.state([3, 4, 4]), self.state([1, 2]),
            self.state([3, 4], mapped=False),
            self.state([3, 4], visible=False), self.state([3, 4], buffer=False),
            self.state([3, 4], app_id='other'), self.state([3, 4]),
        ]

        def poll(check, description):
            for _ in range(8):
                self.assertIsNone(check())
            return check()

        with patch.dict(launch_pair.__globals__, wait=poll):
            self.assertEqual(launch_pair(desk, self.target), {3, 4})
        desk.request_app.assert_called_once_with(self.target)
        desk.record_launch_state.assert_not_called()

    def test_timeout_preserves_live_confirmation_and_does_not_resubmit(self):
        desk = Mock(run=Path('session'))
        state = dict(switcher_ui=dict(catalog_actions=dict(confirmation_stage='layout_changed')))
        with patch.dict(launch_pair.__globals__, wait=Mock(side_effect=AssertionError('timeout'))), \
                patch.object(grouped['helpers'], 'read', return_value=state) as read:
            with self.assertRaisesRegex(AssertionError, 'timeout'):
                launch_pair(desk, self.target)
        desk.request_app.assert_called_once_with(self.target)
        read.assert_called_once_with(desk.run/'shell-state.json')
        desk.record_launch_state.assert_called_once_with('mapping_timeout', state)
