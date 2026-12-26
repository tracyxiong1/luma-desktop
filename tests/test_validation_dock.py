import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from validation_dock import hover_window_control, open_window_menu, window_control_point


class DockWindowMenuTests(unittest.TestCase):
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
