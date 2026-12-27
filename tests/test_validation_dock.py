import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from validation_dock import (dock_drop_timeout, focus_dock, hover_window_control, move_to_verified_edge,
                             open_window_menu, window_control_point)


class SecondaryEdgeTests(unittest.TestCase):
    def test_control_delivery_requires_the_receiving_seat_to_reach_the_edge(self):
        for y in (1, 478):
            with self.subTest(y=y):
                desk = SimpleNamespace(remote=SimpleNamespace(active={'delivery': 'control'}),
                                       send=Mock(), control=Mock())
                desk.control.request.side_effect = [
                    {}, {'remote_pointer_position': [160, y]}, {'remote_pointer_position': [960, y]}]
                with patch('validation_dock.subprocess.check_output') as host:
                    move_to_verified_edge(desk, 960, y)
                host.assert_not_called()
                desk.send.assert_called_once_with('mousemove', 960, y)
                self.assertEqual(desk.control.request.call_count, 3)
                desk.control.request.assert_called_with('metrics')

    def test_native_and_forwarded_host_motion_include_the_window_origin(self):
        for remote in (None, SimpleNamespace(active={'delivery': 'host'})):
            with self.subTest(remote=remote):
                desk = SimpleNamespace(remote=remote, env={'DISPLAY': ':fixture'},
                                       session={'host_window': 91}, send=Mock(), control=Mock())
                with patch('validation_dock.subprocess.check_output',
                           side_effect=['X=30\nY=12\n', 'X=960\nY=1\n', 'X=990\nY=13\n']) as host:
                    move_to_verified_edge(desk, 960, 1)
                desk.control.request.assert_not_called()
                self.assertEqual(host.call_count, 3)
                self.assertEqual(host.call_args_list[0].args[0], ['xdotool', 'getwindowgeometry', '--shell', '91'])
                self.assertEqual(host.call_args.args[0], ['xdotool', 'getmouselocation', '--shell'])
                self.assertEqual(host.call_args.kwargs['env'], desk.env)
                desk.send.assert_called_once_with('mousemove', 960, 1)


class DockDropTimeoutTests(unittest.TestCase):
    def test_xdnd_records_the_held_source_before_probing_its_private_server(self):
        control = Mock()
        control.request.return_value = dict(pointer_window=3, pointer_grabbed=True, pointer_buttons_pressed=1)
        desk = SimpleNamespace(control=control, session=dict(xwayland_display=':17', xwayland_authority='fixture'))
        before = dict(file_drags_started=0, file_drags_finished=0, file_drag_reads=0, file_drag_accepted=False)
        held = dict(before, file_drags_started=1, file_drop_data='private')
        source = Mock(side_effect=[held, dict(held, file_drag_accepted=True)])

        def query(command, env, **options):
            self.assertEqual(source.call_count, 1)
            self.assertEqual((env['DISPLAY'], env['XAUTHORITY']), (':17', 'fixture'))
            if command[0] == 'xdotool':
                return SimpleNamespace(stdout='x:605 y:756 screen:0 window:2097160\n')
            if command[0] == 'xprop':
                self.assertEqual(command[1:3], ('-id', '2097160'))
                return SimpleNamespace(stdout='XdndAware(ATOM) = 5')
            raise OSError('unavailable')

        with patch('validation_dock.subprocess.run', side_effect=query):
            details = dock_drop_timeout(desk, 'reader', 3, (605, 756), lambda _: dict(drop_active=False), before, source)
        self.assertEqual(details['pointer'], 3)
        self.assertFalse(details['x11']['source']['file_drag_accepted'])
        self.assertTrue(details['x11']['after_queries']['file_drag_accepted'])
        self.assertEqual(details['x11']['server']['xdnd'], 'XdndAware(ATOM) = 5')
        self.assertEqual(details['errors'], dict(windows='OSError'))
        self.assertNotIn('private', json.dumps(details))

    def test_native_timeout_survives_a_failed_control_query_without_contacting_x11(self):
        desk = SimpleNamespace(control=Mock())
        desk.control.request.side_effect = OSError('closed')
        with patch('validation_dock.subprocess.run') as command:
            details = dock_drop_timeout(desk, 'reader', 3, (607, 756), lambda _: dict(drop_active=True), None, None)
        command.assert_not_called()
        self.assertTrue(details['observed']['drop_active'])
        self.assertEqual(details['errors'], dict(metrics='OSError'))
        self.assertIsNone(details['x11'])


class DockWindowMenuTests(unittest.TestCase):
    def test_each_right_waits_for_navigation_of_the_same_live_entry(self):
        generation = '7'
        keyboard = dict(active=True, generation=generation, panel='dock')
        control = Mock()
        control.state.return_value = dict(state=dict(dock_keyboard=keyboard))

        def snapshot(key, navigation, entry=generation):
            return dict(state=dict(dock_keyboard=keyboard), shell_root_focused=True,
                        dock_entry=dict(last=dict(entry_generation=generation)),
                        dock_keyboard_focus=dict(key=key, navigation=navigation, entry_generation=entry),
                        switcher_ui=dict(dock_focus='launcher'))

        first = snapshot('application:1', 11)
        target = snapshot('desktops', 12)
        shell = Mock(side_effect=[first, first, first, snapshot('desktops', 12, '6'),
                                  snapshot('desktops', 11), target, target])
        sent = []

        def poll(check, description):
            for _ in range(5):
                value = check()
                if value:
                    return value
            self.fail(description)

        with patch('validation_dock.wait', side_effect=poll):
            focus, visited = focus_dock(control, shell, lambda *keys: sent.append(keys),
                                        lambda: 'desktops', reuse_entry=True)
        self.assertEqual(sent, [('key', 'Right')])
        self.assertEqual(focus, target['dock_keyboard_focus'])
        self.assertEqual(visited, ['application:1'])
        self.assertEqual(shell.call_count, 7)

    def test_panel_focus_is_not_a_reusable_dock_entry(self):
        panel = dict(active=True, generation='5', panel='top')
        dock = dict(active=True, generation='6', panel='dock')
        control = Mock()
        control.state.side_effect = [dict(state=dict(dock_keyboard=value)) for value in (panel, dock)]

        def snapshot(value):
            # The previous bundle only publishes the layout's focused key.
            return dict(state=dict(dock_keyboard=value), shell_root_focused=True,
                        dock_entry=dict(last=dict(entry_generation=value['generation'])),
                        switcher_ui=dict(dock_focus='launcher'))

        shell = Mock(side_effect=[snapshot(panel), snapshot(dock), snapshot(dock)])
        sent = []
        focus, visited = focus_dock(control, shell, lambda *keys: sent.append(keys),
                                    lambda: 'launcher', reuse_entry=True)
        self.assertEqual(sent, [('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')])
        self.assertEqual(focus, dict(key='launcher', navigation=None))
        self.assertEqual(visited, [])

    def test_window_keeps_its_identity_when_application_is_reassigned(self):
        generation = '1'
        dock_keyboard = {'active': True, 'generation': generation}
        window = {'id': 5, 'application': 3, 'shell_panel': None}
        dock = {'id': 6, 'shell_panel': 'dock', 'mapped': True, 'buffer': {'width': 320, 'height': 48}}
        stale = {'application': 3, 'opening': 'popup:1:1', 'visible': True, 'native_focused': False,
                 'items': [{'window': '5'}]}
        before = {
            'state': {'dock_keyboard': dock_keyboard},
            'dock_entry': {'last': {'entry_generation': generation}},
            'shell_root_focused': True,
            'dock_keyboard_focus': {'key': 'application:2', 'entry_generation': generation, 'navigation': 6},
            'switcher_ui': {'dock_buttons': [{'key': 'application:2', 'application': 3}],
                            'window_menus': [stale]},
        }
        opened = {'application': 4, 'opening': 'popup:1:2', 'visible': True, 'native_focused': True,
                  'items': [{'window': '5'}]}
        after = {'switcher_ui': {'window_menus': [stale, opened]}}

        class Control:
            def state(self):
                return {'state': {'windows': [window, dock], 'shell_connected': True,
                                  'dock_keyboard': dock_keyboard}}

        def check_once(check, description):
            result = check()
            self.assertTrue(result, description)
            return result

        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary)
            state = run / 'shell-state.json'
            state.write_text(json.dumps(before))
            inputs = []

            def send_input(*command):
                inputs.append(command)
                if command == ('key', 'Down'):
                    window['application'] = 4
                    state.write_text(json.dumps(after))

            with patch('validation_dock.wait', side_effect=check_once):
                menu, observed, visited = open_window_menu(Control(), run, 5, send_input)
            self.assertEqual(inputs, [
                ('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L'),
                ('key', 'Down'),
            ])
            self.assertEqual(visited, [])
            self.assertEqual(observed, opened)
            self.assertEqual(menu(), opened)

    def test_preview_must_not_cover_the_original_window_rows(self):
        dock = dict(x=16, y=418, geometry_offset=dict(x=0, y=0))
        popup = dict(x=12, y=28, width=280, height=382)
        preview = dict(y=41, height=62)
        button = dict(geometry=dict(x=4, y=-354, width=264, height=28))
        self.assertEqual(window_control_point(button, dock, popup, 1), (152, 78))
        self.assertIsNone(window_control_point(button, dock, popup, 1, below_preview=preview))
        button['geometry']['y'] += 76
        self.assertEqual(window_control_point(button, dock, popup, 2, below_preview=preview), (304, 308))
        button['popup_geometry'] = dict(x=8, y=73, width=264, height=28)
        self.assertIsNone(window_control_point(button, dock, popup, 1, below_preview=preview))
        button['popup_geometry'].update(y=112, height=0)
        self.assertIsNone(window_control_point(button, dock, popup, 1))

    def test_position_uses_popup_origin_and_checks_the_complete_button(self):
        dock = dict(x=200, y=700, geometry_offset=dict(x=4, y=5))
        popup = dict(x=200, y=400, width=300, height=300)
        button = dict(geometry=dict(x=14, y=-285, width=40, height=20))
        self.assertEqual(window_control_point(button, dock, popup, 2), (460, 840))
        button['popup_geometry'] = dict(x=100, y=60, width=40, height=20)
        self.assertEqual(window_control_point(button, dock, popup, 2), (640, 940))
        button['popup_geometry']['x'] = 261
        self.assertIsNone(window_control_point(button, dock, popup, 2))
        self.assertIsNone(window_control_point(button, dock, None, 2))

    def test_overview_waits_for_the_menu_and_the_presented_popup_to_shrink_together(self):
        popup = dict(x=434, y=190, width=280, height=520)
        dock = dict(id=3, shell_panel='dock', mapped=True, visible=True, buffer=dict(width=704))
        button = dict(window='6', operation='application_overview', focused=True, in_view=True, hovered=False,
                      geometry=dict(enabled=True, width=264), popup_geometry=dict(x=8, y=370, width=264, height=26))
        menu = dict(opening='same', native_focused=True, state_controls=[button],
                    desktop_action_toggle=dict(pageHeight=520))
        control, moves = Mock(), []
        control.state.return_value = dict(state=dict(windows=[dock], outputs=[dict(scale=1)]))
        control.request.return_value = dict(shell_popup_geometry=popup, pointer_window=3)

        def observe(check, description):
            self.assertIsNone(check())  # The old button would have the same screen center.
            menu['desktop_action_toggle']['pageHeight'] = 412
            button['popup_geometry']['y'] = 262
            self.assertIsNone(check())
            self.assertIsNone(check())  # A mixed snapshot would send the pointer to y=465.
            popup['height'] = 412
            self.assertIsNone(check())  # New size at the old origin.
            popup['y'] = 298
            self.assertIsNone(check())
            self.assertEqual(moves, [])
            self.assertIsNone(check())
            self.assertEqual(moves, [('mousemove', 573, 573), ('mousemove', 574, 573)])
            self.assertIsNone(check())
            button['hovered'] = True
            return check()

        with patch('validation_dock.wait', side_effect=observe):
            target = hover_window_control(control, lambda: menu, 'same', 6, lambda *args: moves.append(args),
                                          'application_overview')
        self.assertTrue(target['hovered'])

    def test_hold_requires_hover_of_the_original_button_at_its_latest_position(self):
        popup = dict(x=100, y=200, width=300, height=260)
        dock = dict(id=8, shell_panel='dock', mapped=True, visible=True, buffer=dict(width=640))
        button = dict(window='5', operation='maximize', focused=True, in_view=True, hovered=False,
                      geometry=dict(enabled=True, width=30), popup_geometry=dict(x=5, y=10, width=30, height=20))
        menu = dict(opening='old', native_focused=True, state_controls=[button])
        moves = []

        class Control:
            def state(self):
                return dict(state=dict(windows=[dock], outputs=[dict(scale=2)]))

            def request(self, command):
                return dict(shell_popup_geometry=popup, pointer_window=8, pointer_buttons_pressed=0)

        def observe(check, description):
            self.assertIsNone(check())
            menu['opening'] = 'current'
            button['window'] = '6'
            self.assertIsNone(check())
            self.assertEqual(moves, [])
            button['window'] = '5'
            self.assertIsNone(check())
            self.assertIsNone(check())  # Pointer on the Dock alone does not prove hover.
            self.assertEqual(moves[-1], ('mousemove', 240, 440))
            popup['y'] += 40
            button['hovered'] = True
            self.assertIsNone(check())
            self.assertEqual(moves[-1], ('mousemove', 240, 520))
            return check()

        with patch('validation_dock.wait', side_effect=observe):
            target = hover_window_control(Control(), lambda: menu, 'current', 5,
                                          lambda *args: moves.append(args), 'maximize')
        self.assertEqual((target['x'], target['y']), (240, 520))
        self.assertTrue(all(command[0] == 'mousemove' for command in moves))

    def test_hover_timeout_preserves_the_last_gate_without_clicking_or_retrying(self):
        dock = dict(id=8, shell_panel='dock', mapped=True, visible=True, buffer=dict(width=640))
        popup = dict(x=100, y=200, width=300, height=260)

        class Control:
            def state(self):
                return dict(state=dict(windows=[dock, dict(id=5)], outputs=[dict(scale=1)]))

            def request(self, command):
                return dict(shell_popup_geometry=popup, pointer_window=8, pointer_buttons_pressed=0)

        def timeout(check, description):
            self.assertIsNone(check())
            self.assertIsNone(check())
            raise AssertionError('Timed out: ' + description)

        for stage in ('menu', 'button', 'geometry', 'hover'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                run = Path(directory)
                button = dict(window='5', name='private title', operation='application_overview',
                              focused=True, in_view=stage != 'button', hovered=False,
                              geometry=dict(enabled=True, width=30),
                              popup_geometry=dict(x=295 if stage == 'geometry' else 5, y=10, width=30, height=20))
                menu = dict(opening='private identity', native_focused=stage != 'menu', state_controls=[button])
                moves = []
                with patch('validation_dock.wait', side_effect=timeout) as checked:
                    with self.assertRaisesRegex(AssertionError, 'the original state button receives pointer hover'):
                        hover_window_control(Control(), lambda: menu, menu['opening'], 5,
                                             lambda *args: moves.append(args), button['operation'], run=run)
                    checked.assert_called_once()
                evidence = (run/'dock-hover-failure.json').read_text()
                self.assertNotIn('private', evidence)
                details = json.loads(evidence)
                self.assertEqual(details['stage'], stage)
                self.assertTrue(details['same_opening'] and details['target_present'])
                self.assertEqual(details['aim_count'], int(stage == 'hover'))
                self.assertEqual(moves, [('mousemove', 119, 220), ('mousemove', 120, 220)] if stage == 'hover' else [])


if __name__ == '__main__':
    unittest.main()
