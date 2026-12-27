"""AT-SPI notification checks must read the live target even after a focus event."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from validation_notifications import notification_button_point, transient_node


class NotificationButtonTest(unittest.TestCase):
    def test_resize_does_not_mix_the_old_button_and_new_scale(self):
        output = dict(width=640, height=480, scale=1.5, physical_width=960, physical_height=720,
                      configuration_id=1, presented_configuration_id=1, pending_configuration_id=None)
        box = dict(x=513, y=0, width=32, height=28)
        panel = dict(width=640, height=28, notification_button=box)
        self.assertEqual(notification_button_point(output, panel), (794, 21))
        old = dict(panel, width=1280, notification_button=dict(box, x=1059))
        self.assertIsNone(notification_button_point(output, old))
        self.assertIsNone(notification_button_point(output, dict(old, width=640)))
        self.assertIsNone(notification_button_point(output, dict(panel, width=1280)))
        self.assertIsNone(notification_button_point(output, dict(panel, notification_button={})))
        for change in [dict(presented_configuration_id=0), dict(pending_configuration_id=2),
                       dict(physical_width=794), dict(physical_height=21)]:
            with self.subTest(change=change):
                self.assertIsNone(notification_button_point(dict(output, **change), panel))


class TransientFocusTest(unittest.TestCase):
    def setUp(self):
        self.target = dict(service=':1.1', path='/button', name='Remove notice', role='push button',
                           states=['showing', 'visible', 'focused'])
        sender = dict(sender=':1.1', path='/button')
        self.events = [
            dict(sender, member='PropertyChange', args=['accessible-name', 0, 0, 'Remove notice']),
            dict(sender, member='StateChanged', args=['showing', 1]),
            dict(sender, member='StateChanged', args=['focused', 1]),
        ]

    def observe(self, reply):
        probe = Mock()
        probe.request.side_effect = [self.events, reply]
        result = transient_node(probe, 42, ':1.1', 'Remove notice', 'push button', focused=True)
        self.assertEqual(probe.request.call_args_list, [call('events', after=42), call('node', path='/button')])
        return result

    def test_focus_event_cannot_replace_a_live_observation(self):
        self.assertIs(self.observe(self.target), self.target)
        for change in [dict(error='destroyed'), dict(service=':1.2'), dict(path='/replacement'),
                       dict(name='other'), dict(role='label'), dict(states=['showing', 'visible']),
                       dict(states=['showing', 'focused']), dict(states=['visible', 'focused'])]:
            with self.subTest(change=change):
                self.assertIsNone(self.observe(dict(self.target, **change)))
        self.assertIsNone(self.observe({}))

    def test_discovery_uses_the_original_shell_and_path(self):
        for replacement in [dict(sender=':1.2'), dict(path='/other')]:
            with self.subTest(replacement=replacement):
                probe = Mock()
                probe.request.return_value = [dict(self.events[0], **replacement), *self.events[1:]]
                self.assertIsNone(transient_node(probe, 42, ':1.1', 'Remove notice', 'push button', focused=True))
                probe.request.assert_called_once_with('events', after=42)

    def test_visible_label_needs_no_focus_event(self):
        probe = Mock()
        label = dict(self.target, path='/label', name='notice', role='label', states=['showing', 'visible'])
        events = [dict(self.events[0], path='/label', args=['accessible-name', 0, 0, 'notice']),
                  dict(self.events[1], path='/label')]
        probe.request.side_effect = [events, label]
        self.assertIs(transient_node(probe, 42, ':1.1', 'notice', 'label'), label)
        self.assertEqual(probe.request.call_args_list, [call('events', after=42), call('node', path='/label')])
