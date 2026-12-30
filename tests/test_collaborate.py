"""Local viewer protocol, including unavailability and frame-free requests."""
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    import collaborate


class CollaborationClientTests(unittest.TestCase):
    def test_annotation_tools_preserve_pixel_geometry_and_fit_the_wire_limits(self):
        def draw(tool, **options):
            return collaborate.coordinates(dict(tool=tool, **options), [1200, 600], {'launcher': [300, 480]})

        self.assertEqual(draw('point', control='launcher'), [2500, 8000])
        self.assertEqual(draw('point', x=600, y=60), [5000, 1000])
        self.assertEqual(draw('pen', points=[[120, 60], [900, 0], [1200, 600]]),
                         [1000, 1000, 7500, 0, 10000, 10000])
        self.assertEqual(draw('box', points=[[300, 120], [600, 240]]),
                         [2500, 2000, 5000, 2000, 5000, 4000, 2500, 4000, 2500, 2000])
        oval = draw('ellipse', points=[[600, 240], [300, 120]])
        self.assertEqual(oval[:2], oval[-2:])
        self.assertEqual([min(oval[::2]), max(oval[::2]), min(oval[1::2]), max(oval[1::2])],
                         [2500, 5000, 2000, 4000])
        edge = draw('arrow', points=[[300, 0], [1200, 0]])
        self.assertEqual(edge[:4], [2500, 0, 10000, 0])
        self.assertTrue(all(0 <= n <= 10000 for n in edge))
        self.assertEqual(draw('undo'), [])
        self.assertEqual(draw('clear'), [])

    def test_annotation_rejects_out_of_frame_and_ambiguous_geometry(self):
        for request in [
            dict(), dict(tool='type'), dict(tool='point', control='launcher', x=1, y=1),
            dict(tool='point', x=True, y=20), dict(tool='point', x=float('nan'), y=60),
            dict(tool='point', x=800, y=601), dict(tool='point', x=-1, y=0),
            dict(tool='pen', points=[[1, 2]] * 513), dict(tool='pen', points=['12', '23']),
            dict(tool='pen', points=[[0, 0, 1], [1, 1]]), dict(tool='pen', points=[[1, 1]]),
            dict(tool='arrow', points=[[2, 2], [2, 2]]), dict(tool='box', points=[[0, 1], [1, 1]]),
            dict(tool='ellipse', points=[[0, 0], [1, 2], [3, 4]]), dict(tool='undo', points=[]),
        ]:
            with self.subTest(request=request), self.assertRaises(ValueError):
                collaborate.coordinates(request, [800, 600])
        with self.assertRaisesRegex(collaborate.Unavailable, '^unknown_control$'):
            collaborate.coordinates(dict(tool='point', control='launcher'), [800, 600])

    def test_read_only_ink_is_bound_to_a_capture_and_does_not_inspect_or_type(self):
        viewer = collaborate.Viewer(Path('chosen'), Mock())
        viewer.ink_revision = '7'
        viewer.ink_capture = ('ink-fresh', [900, 600])
        viewer.page = Mock()
        viewer.page.evaluate.return_value = None
        viewer.inspect = Mock(side_effect=AssertionError('no control'))
        request = dict(action='annotate', tool='point', target='ink-fresh', x=450, y=120)
        view = dict(state='watching', actions=['annotate'], input=False)
        with self.assertRaisesRegex(collaborate.Unavailable, '^capture_again$'):
            viewer.annotate(dict(request, target='ink-old'), {}, view)
        with self.assertRaisesRegex(collaborate.Unavailable, '^no_frame$'):
            viewer.annotate(request, {}, dict(view, actions=[]))
        viewer.page.evaluate.assert_not_called()
        self.assertTrue(viewer.annotate(request, {}, view)['annotated'])
        self.assertEqual(viewer.page.evaluate.call_args.args[1], dict(revision='7', tool='point', points=[5000, 2000]))
        viewer.page.evaluate.return_value = 'capture_again'
        with self.assertRaisesRegex(collaborate.Unavailable, '^capture_again$'):
            viewer.annotate(request, {}, view)
        viewer.inspect.assert_not_called()
        viewer.page.mouse.click.assert_not_called()
        viewer.page.keyboard.press.assert_not_called()

    def test_annotation_targets_expire_when_board_changes_or_viewer_closes(self):
        viewer = collaborate.Viewer(Path('chosen'), Mock())
        viewer.page = Mock()
        viewer.page.evaluate.side_effect = [
            dict(state='watching', frame=True, actions=[], revision='1'),
            dict(state='watching', frame=True, actions=[], revision='2'),
            dict(state='watching', frame=True, actions=[], revision='2'),
        ]
        with patch.object(collaborate, 'status', return_value=dict(locked=False, input=False)) as status:
            session = dict(runtime='fixture')
            view = viewer.view(session)
            self.assertEqual(collaborate.commands.viewer_commands(view)['annotate'], ['target', 'tool'])
            self.assertNotIn('revision', view)
            viewer.ink_capture = ('ink-one', [640, 480])
            next_view = viewer.view(session)
            self.assertIsNone(viewer.ink_capture)
            with self.assertRaisesRegex(collaborate.Unavailable, '^capture_again$'):
                viewer.annotate(dict(target='ink-one', tool='undo'), session, next_view)
            status.return_value['locked'] = True
            self.assertNotIn('annotate', collaborate.commands.viewer_commands(viewer.view(session)))
            viewer.close()
            self.assertIsNone(viewer.ink_revision)

    def test_tab_worker_cannot_request_desktop_annotations(self):
        viewer = collaborate.Viewer(Path('chosen'), Mock())
        viewer.worker = 'worker'
        viewer.resolve = Mock(return_value=({'runtime': 'fixture'}, False))
        viewer.view = Mock(return_value=dict(state='watching', actions=['annotate'], input=False, frame=True))
        viewer.browser_action = Mock(return_value={})
        viewer.annotate = Mock()
        self.assertNotIn('annotate', viewer.execute(dict(action='capabilities'))['capabilities'])
        with self.assertRaisesRegex(collaborate.Unavailable, '^scope_denied$'):
            viewer.execute(dict(action='annotate', tool='undo'))
        viewer.annotate.assert_not_called()

    def test_different_session_in_same_directory_is_not_followed(self):
        viewer = collaborate.Viewer(Path('chosen'), Mock())
        viewer.identity = (123, '456')
        later = dict(session_pid=123, session_start_ticks='789')
        with patch.object(collaborate, 'read_session', return_value=(later, '')):
            with self.assertRaisesRegex(collaborate.Unavailable, '^session_changed$'):
                viewer.execute(dict(action='connect'))
        viewer.browser.new_page.assert_not_called()

    def test_private_session_with_unavailable_entry_is_not_joined(self):
        with TemporaryDirectory() as directory, patch.object(collaborate, 'matches_owner', return_value=True):
            run = Path(directory)
            session = run/'session.json'
            session.write_text(json.dumps(dict(session_pid=123, session_status='running', remote_status='running',
                                               remote=dict(port=2345, collaboration=True))))
            session.chmod(0o600)
            with self.assertRaisesRegex(collaborate.Unavailable, '^recovering$'):
                collaborate.read_session(run)
            entry = run/'remote-url'
            entry.write_text('not yet available')
            entry.chmod(0o644)
            with self.assertRaisesRegex(collaborate.Unavailable, '^not_private$'):
                collaborate.read_session(run)
            entry.chmod(0o600)
            with self.assertRaisesRegex(collaborate.Unavailable, '^entry_unavailable$'):
                collaborate.read_session(run)

    def test_uncertain_delivery_is_not_repeated_and_browser_detail_is_private(self):
        viewer = Mock()
        viewer.execute.side_effect = RuntimeError('private browser error')
        payload = dict(action='type', target='previous', text='private contents')
        lines = StringIO('[]\ninvalid\n' + json.dumps(payload) + '\n')
        output = StringIO()
        with patch.object(sys, 'stdin', lines), patch.object(sys, 'stdout', output):
            collaborate.serve(viewer)
        viewer.execute.assert_called_once_with(payload)
        viewer.close.assert_called_once()
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()],
                         [dict(input=False, error=code) for code in ('invalid_request', 'invalid_request',
                                                                   'check_result')])

    def test_controls_follow_the_presented_dock_and_omit_disabled_buttons(self):
        dock = dict(shell_panel='dock', geometry_offset=dict(x=10, y=20),
                    presentation=dict(x=100, y=300, scale=0.5))
        bounds = dict(x=20, y=30, width=20, height=40)
        model = dict(switcher_ui=dict(buttons=dict(launcher=bounds), dock_buttons=[
            dict(desktop_id='unavailable', geometry=dict(bounds, enabled=False)),
            dict(desktop_id='hidden', geometry=dict(bounds, visible=False))]))
        with patch.object(collaborate, 'read_model', return_value=model):
            self.assertEqual(collaborate.controls(ROOT, [dock], None), dict(launcher=[110, 315]))

    def test_capture_is_discarded_if_the_grant_expires_during_render(self):
        with TemporaryDirectory() as directory:
            viewer = collaborate.Viewer(Path(directory), Mock())
            viewer.page = Mock()
            viewer.inspect = Mock()
            viewer.page.locator.return_value.screenshot.return_value = b'private'
            for state, flag in (('watching', 'frame'), ('connected', 'input')):
                viewer.view = Mock(return_value=dict(state=state, locked=False, **{flag: False}))
                with self.assertRaisesRegex(collaborate.Unavailable, 'no_frame'):
                    viewer.capture({}, dict(state=state, **{flag: True}))
            self.assertEqual(list(Path(directory).iterdir()), [])


class DesktopContextTests(unittest.TestCase):
    def setUp(self):
        self.window = dict(id=12, app_id='test', title='File', workspace='7', active=True,
                           role='application', visible=True, mapped=True, minimized=False)
        self.state = dict(windows=[self.window], outputs=[dict(width=1024, height=768, configuration_id=1)],
                          applications=[dict(id=41, desktop_id='app.desktop', name='App',
                                             window_ids=[12], instance='private')],
                          workspaces=dict(active='7', desktop_shown=False, entries=[dict(id='7', name='Work')]))
        self.metrics = dict(ime_gate=dict(required_grab_generation=1))
        self.targets = collaborate.Targets()

    def observe(self, **app):
        model, _, _, _ = collaborate.desktop(ROOT, self.state, self.metrics)
        model.update(app=app, controls={})
        model['target'] = self.targets.bind(1, self.state, self.metrics, model)
        return model

    def test_scoped_generation_geometry_and_field_identity(self):
        fields = dict(kind='browser', tab='A', field='one', focus='entry')
        initial = self.observe(**fields)
        self.assertNotIn('instance', initial['applications'][0])
        self.assertEqual(initial['windows'], [initial['window']])
        self.assertEqual(initial['target'], self.observe(**fields)['target'])
        self.assertNotEqual(initial['target'], collaborate.Targets().bind(1, self.state, self.metrics, initial))
        for change in [dict(tab='B'), dict(field='two'), dict(modal='dialog'), dict(focus='button')]:
            altered = self.observe(**{**fields, **change})
            self.assertNotEqual(initial['target'], altered['target'])
            restored = self.observe(**fields)
            self.assertNotEqual(initial['target'], restored['target'])
            initial = restored
        self.metrics['ime_gate']['required_grab_generation'] += 1
        latest = self.observe(**fields)
        self.assertNotEqual(latest['target'], initial['target'])
        self.window['x'] = 42
        self.assertNotEqual(latest['target'], self.observe(**fields)['target'])

    def test_files_target_tracks_truncated_selection_cursor_and_modal_changes(self):
        app = dict(kind='files', focus='listing', selection=[str(i) for i in range(16)], selection_count=17,
                   selection_revision='24', selected_row=3, selected_name='3', conflict_item=None, name_error=None)
        for change in [dict(selection_revision='25'), dict(selected_row=4), dict(selected_name='new'),
                       dict(conflict_item='item-2'), dict(name_error='invalid_name')]:
            with self.subTest(change=change):
                before = self.observe(**app)
                self.assertEqual(before['target'], self.observe(**app)['target'])
                self.assertNotEqual(before['target'], self.observe(**(app | change))['target'])

    def test_switcher_target_tracks_the_selected_window_and_round(self):
        self.state['switcher'] = switcher = dict(active=True, mode='applications', generation=4,
                                                 selection_revision=1, selected=41,
                                                 entries=[dict(id=41, window=13), dict(id=42, window=15)])
        original = self.observe()
        self.assertEqual(original['switcher'], dict(mode='applications', generation=4,
                                                   selection_revision=1, selected=41, window=13))
        switcher['entries'][1]['window'] = 16
        self.assertEqual(original['target'], self.observe()['target'])
        switcher['entries'][0]['window'] = 14
        fallback = self.observe()
        self.assertNotEqual(original['target'], fallback['target'])
        switcher['selection_revision'] += 1
        revised = self.observe()
        self.assertNotEqual(fallback['target'], revised['target'])
        switcher['generation'] += 1
        self.assertNotEqual(revised['target'], self.observe()['target'])

    def test_overview_selection_can_be_reused_in_window_wait(self):
        self.state['overview'] = dict(scope='workspace', selection=None)
        self.assertIsNone(self.observe()['overview']['selected'])
        self.state['overview']['selection'] = dict(window='12')
        selected = self.observe()['overview']['selected']
        self.assertEqual(selected, self.window['id'])
        condition = collaborate.conditions(dict(until=dict(window=selected)))
        del self.state['overview']
        self.assertEqual(collaborate.outcome(condition, self.observe()), 'observed')

    def test_overlay_wait_tracks_the_deepest_modal_and_rejects_a_stale_confirmation(self):
        for overlay, key, preview in [
                ('switcher', 'window', dict(active=True, mode='windows', selected=13,
                                            entries=[dict(id=13, window=13)])),
                ('overview', 'selected', dict(scope='workspace', selection=dict(window='13')))]:
            with self.subTest(overlay=overlay):
                root = dict(self.window, id=13, active=False, blocked_by=14)
                dialog = dict(root, id=14, parent=13, modal_hint=True, blocked_by=None)
                self.state = dict(self.state, windows=[self.window, root, dialog],
                                  overview=None, switcher={})
                self.state[overlay] = preview
                before = self.observe()
                self.assertEqual(before[overlay][key], 14)
                # The compositor publishes the final blocker on every ancestor.
                nested = dict(dialog, id=15, parent=14)
                self.state['windows'].append(nested)
                root['blocked_by'] = dialog['blocked_by'] = 15
                after = self.observe()
                self.assertNotEqual(before['target'], after['target'])
                with self.assertRaisesRegex(collaborate.Unavailable, 'inspect_again'):
                    collaborate.Viewer(ROOT, Mock()).send(
                        dict(action='key', key='Enter', target=before['target']), after)
                self.assertEqual(after[overlay]['source_window'], 13)
                self.assertEqual(after[overlay][key], 15)
                condition = collaborate.conditions(dict(until=dict(window=after[overlay][key], mode='modal')))
                del self.state[overlay]
                self.state['windows'][0] = dict(self.window, active=False)
                nested['active'] = True
                self.assertEqual(collaborate.outcome(condition, self.observe()), 'observed')

    def test_switcher_keeps_distinct_sources_that_share_a_group_modal(self):
        self.state['windows'].extend(dict(self.window, id=n, active=False, blocked_by=15)
                                     for n in (13, 14))
        self.state['windows'].append(dict(self.window, id=15, active=False, modal_hint=True))
        entry = dict(id=41, window=13)
        self.state['switcher'] = dict(active=True, mode='applications', selected=41, entries=[entry])
        first = self.observe()
        entry['window'] = 14
        second = self.observe()
        self.assertEqual(first['switcher']['window'], 15)
        self.assertEqual(second['switcher']['window'], 15)
        self.assertEqual(second['switcher']['selected'], 41)
        self.assertNotEqual(first['target'], second['target'])

    def test_overview_workspace_confirmation_does_not_target_the_previous_card(self):
        self.state['overview'] = overview = dict(scope='workspace', selection=dict(window='12'))
        card = self.observe()
        overview['keyboard_workspace'] = '8'
        workspace = self.observe()
        self.assertIsNone(workspace['overview']['selected'])
        self.assertEqual(workspace['overview']['source_window'], 12)
        self.assertNotEqual(card['target'], workspace['target'])

    def test_overlays_hide_dock_and_editor_even_if_the_underlying_window_is_active(self):
        for change, mode in [(dict(overview={'scope': 'workspace'}), 'overview'),
                             (dict(switcher={'active': True}), 'switcher'),
                             (dict(windows=[dict(self.window, popup_count=1)]), 'popup')]:
            model, visible, _, rects = collaborate.desktop(ROOT, {**self.state, **change}, self.metrics)
            self.assertEqual(model['mode'], mode)
            self.assertFalse(visible or rects or model['app'])

    def test_only_a_confirmed_launcher_search_accepts_text_and_each_opening_expires_the_target(self):
        self.window.update(role='shell', shell_panel='dock', app_id='org.luma.Shell', popup_count=1)
        self.assertEqual(self.observe()['mode'], 'popup')  # Older compositor
        self.metrics['shell_popup_grab'] = False
        self.assertEqual(self.observe()['mode'], 'normal')  # Dock tooltip
        self.metrics['shell_popup_grab'] = True
        viewer = collaborate.Viewer(ROOT, Mock())
        menu = self.observe()
        self.assertEqual(menu['mode'], 'popup')
        with self.assertRaisesRegex(collaborate.Unavailable, 'text_unavailable'):
            viewer.send(dict(action='type', target=menu['target'], text='write'), menu)

        def launcher(opening):
            self.metrics['launcher_search'] = opening
            model, visible, _, rects = collaborate.desktop(ROOT, self.state, self.metrics)
            self.assertFalse(visible or rects)
            self.assertEqual(model['app'], dict(kind='launcher', focus='search'))
            self.assertNotIn(opening, json.dumps(model))
            model['controls'] = {}
            model['target'] = self.targets.bind(1, self.state, self.metrics, model)
            return model

        first = launcher('private-opening-A')
        reopened = launcher('private-opening-B')
        with self.assertRaisesRegex(collaborate.Unavailable, 'inspect_again'):
            viewer.send(dict(action='type', target=first['target'], text='write'), reopened)

    def test_fresh_target_cannot_silently_resume_into_a_search_field_or_different_tab(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        for app, guard in [(dict(kind='notes', focus='find', modal=None), {}),
                           (dict(kind='browser', tab='B'), dict(tab='A')),
                           (dict(kind='browser', field='B'), dict(field='A'))]:
            current = self.observe(**app)
            with self.assertRaisesRegex(collaborate.Unavailable, 'focus_changed'):
                viewer.send(dict(action='type', target=current['target'], text='write', **guard), current)

    def test_moving_pointer_can_change_the_target_before_click(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        viewer.page = Mock()
        canvas = viewer.page.locator.return_value
        canvas.count.return_value = 0
        canvas.bounding_box.return_value = dict(x=0, y=0, width=1024, height=768)
        model = self.observe()
        model['controls'] = {'notes:noteEditor': [50, 60]}
        viewer.observe = Mock(return_value=dict(model, target='changed'))
        with self.assertRaisesRegex(collaborate.Unavailable, 'inspect_again'):
            viewer.send(dict(action='click', control='notes:noteEditor', target=model['target']), model)
        viewer.page.mouse.click.assert_not_called()

    def test_condition_validation_precedes_delivery(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        viewer.resolve = Mock(return_value=({}, False))
        viewer.view = Mock(return_value={'state': 'connected'})
        viewer.inspect = Mock(return_value=self.observe())
        viewer.send = Mock()
        for invalid in [dict(wait={}), dict(wait={'unknown': True}), dict(wait={'dirty': 1}),
                        dict(timeout_ms=-1), dict(timeout_ms=True), dict(timeout_ms=15001)]:
            with self.assertRaises(collaborate.Unavailable):
                viewer.execute(dict(action='key', key='Enter', **invalid))
        viewer.send.assert_not_called()

    def test_only_a_fresh_receipt_for_the_original_window_and_tab_completes_a_wait(self):
        before = self.observe(kind='files', tab=9, result=dict(id='old'), operation=dict(id='pending'))
        cond = {'result': 'new'}
        for value in ['old', 'pending']:
            current = self.observe(kind='files', tab=9, result=dict(id=value, status='success'))
            self.assertIsNone(collaborate.outcome(cond, current, before))
        fresh = dict(id='new', status='error', code='already_exists')
        current = self.observe(kind='files', tab=9, result=fresh)
        self.assertEqual(collaborate.outcome(cond, current, before), 'failed')
        fresh['status'] = 'success'
        self.assertEqual(collaborate.outcome(cond, current, before), 'success')
        self.assertIsNone(collaborate.outcome(cond, dict(current, window={'id': 3}), before))
        self.assertIsNone(collaborate.outcome(cond, self.observe(kind='files', tab=4, result=fresh), before))
        self.assertIsNone(collaborate.outcome(cond, self.observe(kind='files', tab=9, busy=True, result=fresh), before))

    def test_wait_for_files_cursor_and_selection_after_delayed_key(self):
        initial = self.observe(kind='files', selected_row=16, selected_name='17.txt', selection_count=18)
        changed = self.observe(kind='files', selected_row=16, selected_name='17.txt', selection_count=17)
        expected = dict(selected_row=16, selected_name='17.txt', selection_count=17)
        condition = collaborate.conditions(dict(until=expected))
        self.assertIsNone(collaborate.outcome(condition, initial))
        self.assertEqual(collaborate.outcome(condition, changed), 'observed')
        for bad in (dict(selected_row=-2), dict(selection_count=-1), dict(selected_row=True), dict(selected_name=1)):
            with self.assertRaisesRegex(collaborate.Unavailable, 'invalid_condition'):
                collaborate.conditions(dict(until=bad))

    def test_conflict_accepts_only_its_next_item_or_final_receipt(self):
        app = dict(kind='files', tab=9, modal='conflict', conflict_item='first',
                   operation=dict(id='batch', operation='copy'), busy=True)
        before = self.observe(**app)
        cond = {'result': 'new'}
        for change in ({}, dict(modal=None), dict(conflict_item=None),
                       dict(conflict_item='second', operation=dict(id='other'))):
            self.assertIsNone(collaborate.outcome(cond, self.observe(**(app | change)), before))
        second = self.observe(**(app | dict(conflict_item='second')))
        self.assertEqual(collaborate.outcome(cond, second, before), 'needs_decision')
        for status, expected in [('success', 'success'), ('error', 'failed')]:
            result = dict(id='batch', operation='copy', status=status)
            after = self.observe(kind='files', tab=9, modal=None, result=result, busy=False)
            self.assertEqual(collaborate.outcome(cond, after, second), expected)
            self.assertEqual(collaborate.outcome({'modal': None}, after, second), 'observed')
            result['id'] = 'other'
            self.assertIsNone(collaborate.outcome(cond, after, second))

    def test_clipboard_receipt_does_not_wait_for_an_unrelated_worker(self):
        app = dict(kind='files', tab=9, focus='listing', busy=True)
        before = self.observe(**app, operation=dict(id='pending'))
        for key, operation in [('Control+c', 'clipboard_copy'), ('Control+x', 'clipboard_cut')]:
            cond = collaborate.conditions(dict(action='key', key=key), before)
            receipt = dict(id='fresh', operation=operation, status='success')
            current = self.observe(**app, result=receipt)
            self.assertEqual(collaborate.outcome(cond, current, before), 'success')
            self.assertEqual(collaborate.outcome({'result': 'new'}, current, before), 'success')
            self.assertIsNone(collaborate.outcome({'result': 'new', 'busy': False}, current, before))
            receipt['status'] = 'error'
            self.assertEqual(collaborate.outcome(cond, current, before), 'failed')
            explicit = {'result': 'new', 'busy': False}
            self.assertIsNone(collaborate.outcome(explicit, current, before))
            idle = self.observe(**dict(app, busy=False), result=receipt)
            self.assertEqual(collaborate.outcome(explicit, idle, before), 'failed')
            self.assertEqual(collaborate.outcome({'result': 'new'}, current, before), 'failed')
            receipt['id'] = 'pending'
            self.assertIsNone(collaborate.outcome(cond, current, before))

    def test_decision_wait_uses_its_own_receipt_even_if_the_next_job_has_finished(self):
        before = self.observe(kind='files', tab=9, modal='conflict', operation=dict(id='A'))
        copy = dict(id='A', operation='copy', status='success', code='completed')
        mkdir = dict(id='B', operation='mkdir', status='error', code='already_exists')
        current = self.observe(kind='files', tab=9, busy=False, result=mkdir, conflict_result=copy)
        viewer = collaborate.Viewer(ROOT, Mock())
        viewer.observe = Mock(return_value=current)
        request = dict(timeout_ms=0)
        condition = dict(result='new', busy=False)
        reply = viewer.wait_until(request, condition, before)
        self.assertEqual(reply['outcome'], 'success')
        self.assertEqual(reply['app']['result'], copy)
        self.assertEqual(current['app']['result'], mkdir)
        self.assertEqual(collaborate.outcome(condition, current, before), 'success')
        unrelated = self.observe(kind='files', tab=9, operation=dict(id='B'))
        self.assertIsNone(collaborate.outcome(condition, current, unrelated))
        # The next batch may itself be asking a question by the first poll.
        prompt = self.observe(kind='files', tab=9, operation=dict(id='B'), modal='conflict',
                              busy=True, conflict_result=copy)
        self.assertEqual(collaborate.outcome({'result': 'new'}, prompt, before), 'success')
        self.assertIsNone(collaborate.outcome(condition, prompt, before))
        for change in (dict(tab=10), dict(conflict_result=dict(copy, id='C')), dict(busy=True)):
            viewer.observe.return_value = dict(current, app=current['app'] | change)
            self.assertEqual(viewer.wait_until(request, condition, before)['outcome'], 'timeout')

    def test_invalid_name_does_not_send_enter_or_wait_for_a_nonexistent_receipt(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        viewer.resolve = Mock(return_value=({}, False))
        viewer.view = Mock(return_value={'state': 'connected'})
        viewer.page = Mock()
        viewer.wait_until = Mock()
        for modal, reason in [('mkdir', 'invalid_name'), ('rename', 'unchanged')]:
            model = self.observe(kind='files', modal=modal, focus='destination', name_error=reason)
            viewer.inspect = Mock(return_value=model)
            for opts in ({}, dict(wait={'result': 'new'})):
                with self.assertRaisesRegex(collaborate.Unavailable, '^'+reason+'$'):
                    viewer.execute(dict(action='key', key='Enter', target=model['target'], **opts))
            with self.assertRaisesRegex(collaborate.Unavailable, 'inspect_again'):
                viewer.execute(dict(action='key', key='Enter', target='stale'))
        viewer.page.locator.assert_not_called()
        viewer.wait_until.assert_not_called()

    def test_wait_stops_on_revocation_without_replaying_or_publishing_the_last_frame(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        model = self.observe(kind='files', focus='listing')
        viewer.resolve = Mock(return_value=({}, False))
        viewer.view = Mock(return_value={'state': 'connected'})
        viewer.inspect = Mock(return_value=model)
        viewer.send = Mock()
        viewer.observe = Mock(side_effect=collaborate.Unavailable('no_control'))
        reply = viewer.execute(dict(action='key', key='Control+v', target=model['target']))
        self.assertEqual(reply, dict(error='no_control', input=False, outcome='unknown', sent=True))
        viewer.send.assert_called_once()

    def test_notes_overwrite_requires_a_new_target_and_decision(self):
        name = self.observe(kind='notes', slot=1, focus='name', modal='save', dirty=True)
        replace = self.observe(kind='notes', slot=1, focus='replace', modal='save', dirty=True)
        self.assertNotEqual(name['target'], replace['target'])
        self.assertEqual(collaborate.outcome(dict(result='new'), replace, name), 'needs_decision')
        self.assertIsNone(collaborate.outcome(dict(result='new'), replace, replace))
        with self.assertRaisesRegex(collaborate.Unavailable, 'text_unavailable'):
            collaborate.Viewer(ROOT, Mock()).send(dict(action='type', target=replace['target'], text='x'), replace)

    def test_notes_first_save_waits_for_parent_focus_after_the_receipt_arrives(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        before = self.observe(kind='notes', slot=1, modal='save', dirty=True)
        saved = self.observe(kind='notes', slot=1, modal=None, dirty=False, result=dict(id=1, status='success'))
        viewer.observe = Mock(side_effect=[dict(saved, target='changing'), saved, saved])
        with patch.object(collaborate.time, 'sleep'):
            reply = viewer.wait_until({}, dict(result='new', dirty=False), before)
        self.assertEqual(reply['outcome'], 'success')
        self.assertEqual(reply['target'], saved['target'])
        self.assertEqual(viewer.observe.call_count, 3)

    def test_wait_for_missing_modal_is_not_satisfied_by_an_unknown_application(self):
        viewer = collaborate.Viewer(ROOT, Mock())
        viewer.observe = Mock(return_value=self.observe())
        reply = viewer.wait_until(dict(timeout_ms=0), dict(modal=None))
        self.assertEqual(reply['outcome'], 'timeout')
        self.assertFalse(reply['sent'])
