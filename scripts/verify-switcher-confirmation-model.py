#!/usr/bin/env python3
"""Check immutable confirmation identity before Qt transports the request."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shell'))
from actions import ActionError, DockActions
from switcher_actions import PreviewActions, SwitcherConfirmations


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.registration = DockActions()
        self.registration.register('core', '7', True)
        self.actions = SwitcherConfirmations(self.registration)
        self.state = dict(active=True, generation=9007199254740993,
                          selection_revision=9007199254740999,
                          selected=9007199254740995,
                          entries=[dict(id=9007199254740995, window=9007199254740997)])

    def test_full_u64_identity_survives_message_and_shared_reply(self):
        handle = self.actions.begin(self.state, '17')
        action = self.actions.finish(handle, self.state, '18')
        self.assertEqual(action.message()['action'], dict(type='confirm_switcher',
                         generation='9007199254740993', entry='9007199254740995',
                         window='9007199254740997', selection_revision='9007199254740999'))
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

    def test_return_to_original_selection_cannot_reuse_old_confirmation(self):
        handle = self.actions.begin(self.state, '17')
        self.state['selection_revision'] += 2
        with self.assertRaisesRegex(ActionError, 'switcher_selection_changed'):
            self.actions.finish(handle, self.state, '18')
        self.assertNotIn(handle, self.registration.presses)
        fresh = self.actions.begin(self.state, '19')
        self.assertEqual(self.actions.finish(fresh, self.state, '20').selection_revision,
                         '9007199254741001')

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
        self.assertEqual(action.message()['action']['selection_revision'], '9007199254740999')


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.registration = DockActions()
        self.registration.register('core', '7', True)
        self.now = 0
        self.actions = PreviewActions(self.registration, clock=lambda: self.now)
        self.state = dict(active=False, generation=0, selected=None, entries=[])

    def test_first_start_retains_zero_previous_generation_and_original_pair(self):
        handle = self.actions.begin(self.state, 'start', 'applications', False, '17')
        action = self.actions.finish(handle, self.state, '18')
        self.assertEqual(action.message()['action'], dict(type='start_switcher',
            previous_generation='0', mode='applications'))
        self.assertEqual(action.message()['trigger'], dict(press='17', release='18'))

    def test_inactive_newer_round_cannot_relabel_delayed_start(self):
        handle = self.actions.begin(self.state, 'start', 'windows', False, '17')
        self.state['generation'] = 1
        with self.assertRaisesRegex(ActionError, 'switcher_selection_changed'):
            self.actions.finish(handle, self.state, '18')
        self.assertEqual(len(self.actions.presses), 0)

    def activate(self):
        self.state.update(active=True, generation=9007199254740993, selected=3,
                          entries=[dict(id=3, window=4), dict(id=5, window=6)])

    def test_cycle_binds_original_selected_entry(self):
        self.activate()
        handle = self.actions.begin(self.state, 'cycle', '', True, '17')
        self.state['selected'] = 5
        with self.assertRaisesRegex(ActionError, 'switcher_selection_changed'):
            self.actions.finish(handle, self.state, '18')

    def test_cancel_follows_same_round_even_if_selected_entry_changes(self):
        self.activate()
        handle = self.actions.begin(self.state, 'cancel', '', False, '17')
        self.state['selected'] = 5
        action = self.actions.finish(handle, self.state, '18')
        self.assertEqual(action.message()['action'], dict(type='cancel_switcher', generation='9007199254740993'))

    def test_expired_gesture_has_no_accessibility_fallback(self):
        handle = self.actions.begin(self.state, 'start', 'applications', False, '17')
        self.now = 31
        with self.assertRaisesRegex(ActionError, 'press_unavailable'):
            self.actions.finish(handle, self.state, '18')
        self.assertEqual(self.registration.invocation, 0)

    def test_explicit_accessibility_shares_monotonic_registration_counter(self):
        self.registration.accessible('1')
        action = self.actions.accessible(self.state, 'start', 'applications', False)
        self.assertEqual(action.message()['invocation'], '2')
        self.registration.register('new', '8', True)
        with self.assertRaisesRegex(ActionError, 'shell_generation_mismatch'):
            self.actions.submitted(3, action)


if __name__ == '__main__':
    unittest.main()
