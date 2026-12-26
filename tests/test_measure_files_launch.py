"""Offline evidence and failure-path checks for the Dock launch measurement."""
from contextlib import contextmanager
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    TOOL = runpy.run_path(str(SCRIPTS/'measure-files-launch.py'))


class FilesLaunch(unittest.TestCase):
    def setUp(self):
        self.w = dict(id=32, pid=12, role='application', app_id=TOOL['APP'], backend='wayland',
                      active=True, mapped=True, visible=True, buffer=True, layout_pending=False, application=77)

    def test_window_before_registration_and_delayed_focus(self):
        row = {}
        observe = TOOL['observe']
        self.assertFalse(observe(row, set(), [dict(self.w, active=False, buffer=None)], set(), 2))
        self.assertFalse(observe(row, {(12, '82')}, [dict(self.w, active=False)], set(), 7))
        self.assertTrue(observe(row, {(12, '82')}, [self.w], set(), 19))
        self.assertEqual([row[k+'_ms'] for k in ('window','launch','buffer','visible','focus')], [2,7,7,7,19])
        self.assertEqual((row['pid'],row['start_ticks']), (12,'82'))

    def test_no_stale_or_ambiguous_process_or_window(self):
        observe = TOOL['observe']
        for fresh, visible, old in (({(11,'55')}, [self.w], set()), ({(12,'82')}, [self.w], {32}),
                                    ({(11,'55'),(12,'82')}, [self.w], set()),
                                    ({(12,'82')}, [self.w,self.w], set())):
            with self.assertRaises((ValueError, AssertionError)):
                observe({}, fresh, visible, old, 5)
        row = {}
        self.assertTrue(observe(row, {(12,'82')}, [self.w], set(), 6))
        with self.assertRaises(AssertionError):
            observe(row, {(12,'91')}, [self.w], set(), 9)
        with self.assertRaises(AssertionError):
            observe(row, {(12,'82')}, [dict(self.w,id=33)], set(), 9)

    def test_require_the_launch_binding_and_presented_geometry(self):
        app = dict(id=77, desktop_id=TOOL['ENTRY'], identity_source='session_launch')
        row = dict(pid=12, window_id=32)
        state = dict(windows=[self.w], applications=[app])
        presented = TOOL['presented']
        self.assertIs(presented(state, row), self.w)
        for change in (dict(visible=False), dict(buffer=None), dict(active=False), dict(layout_pending=True)):
            self.assertIsNone(presented(dict(state,windows=[self.w|change]), row))
        for change in (dict(identity_source='app_id'), dict(desktop_id='other.desktop'), dict(id=78)):
            self.assertIsNone(presented(dict(state,applications=[app|change]), row))

    def test_pointer_is_trusted_and_observed_once_at_the_requested_point(self):
        click = dict(trusted=True, primary=True, canvas=True, button=0, x=92, y=614)
        check = TOOL['check_click']
        self.assertIs(check([click],(92,615)), click)
        for events in ([], [click,click], [dict(click,trusted=False)], [dict(click,primary=False)],
                       [dict(click,canvas=False)], [dict(click,button=2)], [dict(click,y=514)]):
            with self.assertRaises((ValueError,AssertionError)):
                check(events,(92,615))

    def listing(self):
        box = dict(x=5, y=8, width=200, height=24, enabled=True)
        row = dict(index=0, name='Documents', geometry=box)
        view = dict(rootActive=True, nativeFocused=True, listingFocused=True, listing=box, visibleRows=[row])
        entry = dict(name='Documents', directory=True, readable=True, unavailable=False)
        return dict(window_slot=1, path='/private', busy=False, error='', generation=3, rows=[entry],
                    ui=view, selected=0, selected_rows=[0])

    def test_listing_requires_a_visible_focused_row_of_the_loaded_folder(self):
        check = TOOL['check_listing']
        state, home = self.listing(), Path('/private')
        view = state['ui']
        row, = view['visibleRows']
        box, entry = row['geometry'], state['rows'][0]
        self.assertEqual(check(state, home), dict(generation=3, index=0, visible_rows=1))
        for change in (dict(busy=True), dict(path='/other'), dict(rows=[dict(entry, name='other')]),
                       dict(ui=dict(view, nativeFocused=False)), dict(ui=dict(view, listingFocused=False)),
                       dict(ui=dict(view, visibleRows=[])),
                       dict(ui=dict(view, visibleRows=[dict(row, geometry=dict(box, visible=False))])),
                       dict(ui=dict(view, visibleRows=[dict(row, geometry=dict(box, y=45))]))):
            with self.assertRaises((ValueError, AssertionError)):
                check(state|change, home)

    def test_row_click_requires_a_transition_in_the_same_window_and_listing(self):
        click = TOOL['click_listing']
        home, selected = Path('/private'), self.listing()
        empty = dict(selected, selected_rows=[])
        row = dict(pid=12, window_id=32, listing=TOOL['check_listing'](selected, home))
        app = dict(id=77, desktop_id=TOOL['ENTRY'], identity_source='session_launch')
        state = dict(windows=[self.w], applications=[app])
        desk = Mock()
        desk.state.return_value = state

        def once(predicate, *args):
            value = predicate()
            self.assertIsNotNone(value)
            return value

        with patch.dict(click.__globals__, wait=once):
            def exercise(*results, initial=selected):
                return click(desk, row, initial, home, Mock(side_effect=results))

            self.assertEqual(exercise(empty, selected), dict(input='Playwright', before=[], after=[0]))
            desk.send.assert_called_once_with('key', 'Escape')
            desk.click.assert_called_once_with(self.w, empty['ui']['visibleRows'][0]['geometry'])
            desk.reset_mock()
            exercise(selected, initial=empty)
            desk.send.assert_not_called()
            for results in ([selected], [empty, empty], [empty, dict(selected, generation=4)],
                            [empty, dict(selected, selected_rows=[1])], [empty, dict(selected, selected=1)]):
                with self.assertRaises(AssertionError):
                    exercise(*results)
            desk.state.side_effect = [state, dict(state, windows=[dict(self.w, id=33)])]
            with self.assertRaises(AssertionError):
                exercise(empty, selected)

    def test_control_failure_releases_the_launched_session_and_rechecks_the_seal(self):
        @contextmanager
        def launched(*a, **kw):
            try:
                yield None, {'runtime': str(base/'runtime')}
            finally:
                calls.append('stop')
        calls = []
        target = SimpleNamespace(root=Path('/unused'), manifest=None, launch=launched,
                                 check_seal=lambda report: calls.append('seal'))
        measure = TOOL['measure']
        args = SimpleNamespace(installed_bundle=None, direct_desktop=True)
        report = {}
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, 'path', [str(SCRIPTS), *sys.path]), patch.dict(measure.__globals__,
                DesktopTarget=lambda *args: target, sources=lambda product: {},
                ControlClient=Mock(side_effect=RuntimeError('fixture failure'))):
            base = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
                measure(args, base, report)
        self.assertEqual(calls, ['stop','seal'])
        self.assertTrue(report['cleanup'] and report['sources_unchanged'])
