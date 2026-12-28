#!/usr/bin/env python3
"""Window menu availability and original operation identity before transport."""
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'shell'))
from actions import ActionError, DockActions
from window_actions import MenuOwner, WindowActions, menu_window_operations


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


class WindowMenuAvailabilityTests(unittest.TestCase):
    def test_core_controls_override_state_inference(self):
        chooser = dict(mapped=True, minimized=False, layout_pending=False, fullscreen=False,
                       can_close=True, can_minimize=False)
        # Missing controls stay unavailable, even if local state would imply them.
        self.assertEqual(set(menu_window_operations(chooser, {})), {'activate', 'close'})
        pending = chooser | dict(layout_pending=True, can_unmaximize=True, can_fullscreen=True,
                                 can_move_to_other_display=True, can_tile=True)
        self.assertEqual(set(menu_window_operations(pending, {'tile_left': ''})),
                         {'activate', 'close', 'unmaximize', 'fullscreen'})
        self.assertFalse(menu_window_operations(pending | dict(mapped=False), {}))

    def test_graceful_close_requires_a_live_capable_window(self):
        window = dict(mapped=True, minimized=False, restoring=False, layout_pending=True,
                      fullscreen=False, can_close=True)
        self.assertIn('close', menu_window_operations(window, {}))
        self.assertIn('close', menu_window_operations(window | {'minimized': True}, {}))
        for unavailable in ({'can_close': False}, {'mapped': False}, {'restoring': True}):
            with self.subTest(unavailable=unavailable):
                self.assertNotIn('close', menu_window_operations(window | unavailable, {}))

    def test_only_applicable_operations_are_available(self):
        normal = dict(mapped=True, minimized=False, layout_pending=False, fullscreen=False)
        floating = {'activate', 'minimize', 'maximize', 'fullscreen'}
        cases = (
            ('floating', {}, floating),
            ('horizontal', {'maximized_horizontal': True}, floating | {'unmaximize'}),
            ('vertical', {'maximized_vertical': True}, floating | {'unmaximize'}),
            ('filled', dict(maximized_horizontal=True, maximized_vertical=True),
             {'activate', 'minimize', 'unmaximize', 'fullscreen'}),
            ('fullscreen', dict(fullscreen=True, can_move_to_other_display=True),
             {'activate', 'minimize', 'unfullscreen', 'move_to_other_display'}),
            ('minimized', {'minimized': True}, {'activate'}),
            ('minimized with another display', {'minimized': True, 'can_move_to_other_display': True},
             {'activate', 'move_to_other_display'}),
            ('minimized with one filled axis', {'minimized': True, 'maximized_vertical': True},
             {'activate', 'unmaximize'}),
            ('minimized fullscreen', {'minimized': True, 'fullscreen': True, 'maximized_horizontal': True},
             {'activate', 'unfullscreen'}),
            ('minimized pending restoration', {'minimized': True, 'layout_pending': True,
                                               'maximized_horizontal': True,
                                               'requested_mode': {'fullscreen': False}},
             {'activate'}),
            ('minimize during an in-flight restore', {'restoring': True, 'layout_pending': True,
                                                      'can_close': True},
             {'activate', 'minimize'}),
            ('pending', {'layout_pending': True}, {'activate'}),
            ('withdrawn', {'mapped': False}, set()),
        )
        for name, state, expected in cases:
            with self.subTest(state=name):
                self.assertEqual(set(menu_window_operations(normal | state, {})), expected)

    def test_tiling_requires_support_and_an_available_slot(self):
        window = dict(mapped=True, minimized=False, layout_pending=False, fullscreen=False, can_tile=True)
        restrictions = {'tile_left': '', 'tile_right': 'The window is too large.', 'untile': 'The window is floating.'}
        available = set(menu_window_operations(window, restrictions))
        self.assertEqual(available.intersection(restrictions), {'tile_left'})
        self.assertFalse(set(menu_window_operations(window | {'can_tile': False}, restrictions)).intersection(restrictions))

    def test_pending_modes_expose_inverse_actions_without_enabling_geometry_changes(self):
        window = dict(mapped=True, minimized=False, layout_pending=True, fullscreen=False,
                      can_close=True, can_move_to_other_display=True, can_tile=True)
        base = {'activate', 'close'}
        for axes, fullscreen, expected in (
            ((True, True), False, {'unmaximize', 'fullscreen'}),
            ((True, True), True, {'unmaximize', 'unfullscreen'}),
            ((False, False), True, {'maximize', 'unfullscreen'}),
            ((True, False), True, {'maximize', 'unmaximize', 'unfullscreen'}),
        ):
            with self.subTest(axes=axes, fullscreen=fullscreen):
                requested_mode = dict(maximized_horizontal=axes[0], maximized_vertical=axes[1],
                                      fullscreen=fullscreen)
                operations = menu_window_operations(window | {'requested_mode': requested_mode}, {'tile_left': ''})
                self.assertEqual(set(operations), base | expected)
        self.assertEqual(set(menu_window_operations(window, {'tile_left': ''})), base)


if __name__=='__main__':
    unittest.main()
