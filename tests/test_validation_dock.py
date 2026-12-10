import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from validation_dock import open_window_menu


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


if __name__ == '__main__':
    unittest.main()
