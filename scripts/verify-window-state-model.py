#!/usr/bin/env python3
"""Immutable operation/target and actor boundaries before window-state transport."""
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'shell'))
from actions import ActionError, DockActions
from window_actions import MenuOwner, WindowActions


class WindowStateTests(unittest.TestCase):
    def setUp(self):
        self.registration = DockActions()
        self.registration.register('core', '7', True)
        self.actions = WindowActions(self.registration)
        self.owner = MenuOwner('popup', 2, 3, 'original-item', '9007199254740993')

    def test_original_operation_and_full_window_identity_survive_transport(self):
        handle = self.actions.begin(self.owner, '17', 'maximize')
        action = self.actions.finish(handle, self.owner, '18', 'maximize')
        self.assertEqual(action.message()['action'], dict(type='set_window_state',
            window='9007199254740993', operation='maximize'))
        self.assertEqual(action.message()['trigger'], dict(press='17',release='18'))
        self.assertNotIn('popup_context', action.message())

    def test_new_operation_cannot_reuse_original_press(self):
        handle = self.actions.begin(self.owner, '17', 'maximize')
        with self.assertRaisesRegex(ActionError, 'window_operation_changed'):
            self.actions.finish(handle, self.owner, '18', 'fullscreen')
        with self.assertRaisesRegex(ActionError, 'press_unavailable'):
            self.actions.finish(handle, self.owner, '18', 'maximize')

    def test_replacement_target_or_opening_cannot_reuse_original_press(self):
        for replacement in [replace(self.owner, window='2'), replace(self.owner, opening=4)]:
            handle = self.actions.begin(self.owner, '17', 'minimize')
            with self.assertRaisesRegex(ActionError, 'menu_owner_changed'):
                self.actions.finish(handle, replacement, '18', 'minimize')

    def test_shell_replacement_cannot_inherit_layout_press(self):
        handle = self.actions.begin(self.owner, '17', 'maximize')
        self.registration.register('core', '8', True)
        with self.assertRaisesRegex(ActionError, 'shell_generation_mismatch'):
            self.actions.finish(handle, self.owner, '18', 'maximize')

    def test_accessibility_keeps_original_context_and_shared_invocation(self):
        action = self.actions.accessible(self.owner, '19', 'fullscreen')
        self.assertEqual(action.message()['actor'], 'native_accessibility')
        self.assertEqual(action.message()['popup_context'], '19')
        self.assertNotIn('trigger', action.message())
        self.assertEqual(self.registration.invocation, 1)
        self.registration.native_accessibility = False
        with self.assertRaisesRegex(ActionError, 'native_accessibility_unavailable'):
            self.actions.accessible(self.owner, '19', 'minimize')


if __name__=='__main__':
    unittest.main()
