#!/usr/bin/env python3
"""Check immutable confirmation identity before Qt transports the request."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shell'))
from actions import ActionError, DockActions
from switcher_actions import SwitcherConfirmations


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.registration = DockActions()
        self.registration.register('core', '7', True)
        self.actions = SwitcherConfirmations(self.registration)
        self.state = dict(active=True, generation=9007199254740993,
                          selected=9007199254740995,
                          entries=[dict(id=9007199254740995, window=9007199254740997)])

    def test_full_u64_identity_survives_message_and_shared_reply(self):
        handle = self.actions.begin(self.state, '17')
        action = self.actions.finish(handle, self.state, '18')
        self.assertEqual(action.message()['action'], dict(type='confirm_switcher',
                         generation='9007199254740993', entry='9007199254740995',
                         window='9007199254740997'))
        self.registration.submitted(42, action)
        self.registration.reply(42, dict(epoch='core', action_id=action.action_id,
                                status='accepted', consumed=True, action_state='applied'))
        self.assertEqual(self.registration.last['status'], 'accepted')

    def test_selected_entry_same_id_but_new_window_cannot_replace_press_target(self):
        handle = self.actions.begin(self.state, '17')
        self.state['entries'][0]['window'] += 1
        with self.assertRaisesRegex(ActionError, 'switcher_selection_changed'):
            self.actions.finish(handle, self.state, '18')
        self.assertNotIn(handle, self.registration.presses)

    def test_reopened_preview_cannot_reuse_old_confirmation(self):
        handle = self.actions.begin(self.state, '17')
        self.state['generation'] += 1
        with self.assertRaisesRegex(ActionError, 'switcher_selection_changed'):
            self.actions.finish(handle, self.state, '18')

    def test_new_shell_registration_does_not_relabel_press(self):
        handle = self.actions.begin(self.state, '17')
        self.registration.register('new-core', '8', True)
        with self.assertRaisesRegex(ActionError, 'press_unavailable'):
            self.actions.finish(handle, self.state, '18')

    def test_missing_receipt_has_no_accessibility_fallback(self):
        with self.assertRaisesRegex(ActionError, 'receipt_unavailable'):
            self.actions.begin(self.state, '')
        self.assertEqual(self.registration.invocation, 0)
        action = self.actions.accessible(self.state)
        self.assertEqual(action.message()['actor'], 'native_accessibility')
        self.assertEqual(action.message()['invocation'], '1')


if __name__ == '__main__':
    unittest.main()
