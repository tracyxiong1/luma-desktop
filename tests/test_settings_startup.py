"""Check launch attribution independently of the desktop and Qt."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    TOOL = runpy.run_path(str(SCRIPTS/'verify-settings-initial-layout.py'))


class SettingsStartup(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.result = dict(
            fallback=dict(pid=20, launch_desktop_id=TOOL['FIXTURE_DESKTOP_ID']),
            observed=dict(pid=21, launch_desktop_id=TOOL['DESKTOP_ID']),
            startup_ns=dict(
                fallback=dict(mapped=6, presented=7, drawer_request=8, appearance_request=10,
                              release_work_area=12, recovered=14, close_request=15, removed=16),
                observed=dict(mapped=18, presented=19, close_request=20, removed=21)))
        self.events = [dict(phase='before_enter', selected=self.result[label]['launch_desktop_id'], monotonic_ns=t)
                       for label, t in (('fallback', 1), ('observed', 17))]
        times = dict(main=2, qml_root_created=3, shown=4, frame_swapped_callback=5,
                     drawer_open=9, appearance_open=11, work_area_available=13)
        self.probe = dict(pid=20, timestamps={k: dict(monotonic_ns=t) for k, t in times.items()})

    def finish(self):
        (self.root/'launcher-input.jsonl').write_text('\n'.join(map(json.dumps, self.events)))
        (self.root/'settings-startup.json').write_text(json.dumps(self.probe))
        result = deepcopy(self.result)
        TOOL['finish_startup_trace'](self.root, result)
        return result['startup_ns']

    def test_only_the_delayed_entry_publishes_internal_times(self):
        times = self.finish()
        self.assertEqual(times['probe'], self.probe)
        self.assertEqual(times['fallback']['before_enter'], 1)
        self.assertEqual(times['observed']['before_enter'], 17)
        self.assertNotIn('probe', times['observed'])

    def test_reject_overlapping_duplicate_or_unrelated_launches(self):
        self.events.append(self.events[0])
        with self.assertRaises(ValueError):
            self.finish()
        self.events.pop()
        self.events[1]['monotonic_ns'] = 12
        with self.assertRaises(AssertionError):
            self.finish()
        self.events[1]['monotonic_ns'] = 17
        self.probe['pid'] = 21
        with self.assertRaises(AssertionError):
            self.finish()

    def test_reject_stale_or_late_observations(self):
        for step, stamp in (('shown', 13), ('frame_swapped_callback', 16),
                            ('drawer_open', 7), ('appearance_open', 13), ('work_area_available', 11)):
            with self.subTest(step=step), patch.dict(self.probe['timestamps'][step], monotonic_ns=stamp):
                with self.assertRaises(AssertionError):
                    self.finish()
