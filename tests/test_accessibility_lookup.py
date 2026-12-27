"""Verify the short-lived focus lookup without a live AT-SPI registry."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
Accessibility = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']


class AccessibilityLookupTest(unittest.TestCase):
    def test_event_only_selects_a_live_path_from_the_current_shell(self):
        with patch.dict(sys.modules, {'gi': Mock(), 'gi.repository': Mock()}):
            probe_type = runpy.run_path(str(ROOT / 'tests/clients/atspi_probe.py'))['Probe']
        probe = probe_type.__new__(probe_type)
        probe.service = ':1.4'
        probe.paths = {'/first', '/last'}
        probe.events = [dict(sender=sender, path=path, member='StateChanged', args=('focused', value))
                        for sender, path, value in [(':1.4', '/first', 1), (':1.4', '/last', 1),
                                                    (':1.4', '/first', 0), (':1.4', '/retired', 1),
                                                    (':1.3', '/first', 1)]]
        probe.node = Mock(return_value={'name': 'New Desktop'})
        self.assertEqual(probe.dispatch({'command': 'focus_candidate'}), probe.node.return_value)
        probe.node.assert_called_once_with('/last')
        probe.service = ':1.5'
        self.assertIsNone(probe.dispatch({'command': 'focus_candidate'}))
        probe.node.assert_called_once()

    def test_stale_focus_or_hidden_delegate_requires_a_new_snapshot(self):
        actor = Accessibility.__new__(Accessibility)
        node = dict(name='New Desktop', role='push button', states=['showing', 'visible', 'focused'])
        actor.request = Mock(return_value=node)
        actor.node = Mock()
        self.assertIs(actor.focused_node('New Desktop', 'push button'), node)
        actor.node.assert_not_called()
        for changed in (None, dict(node, error='retired'), dict(node, name='Other'),
                        dict(node, role='menu'), dict(node, states=['visible', 'showing']),
                        dict(node, states=['focused', 'visible']), dict(node, states=['focused', 'showing'])):
            with self.subTest(changed=changed):
                actor.request.return_value = changed
                actor.node.reset_mock()
                self.assertIs(actor.focused_node('New Desktop', 'push button'), actor.node.return_value)
                actor.node.assert_called_once_with('New Desktop', 'push button', focused=True)
