"""Only a known active primary transport should appear in the menu bar."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'shell'))
from panel_network import PanelNetwork


class PanelLink(unittest.TestCase):
    def snapshot(self, state, transport):
        observer = Mock()
        observer._primary = PanelNetwork._primary.__get__(observer)
        observer._signal = PanelNetwork._signal.__get__(observer)
        observer.read_properties.side_effect = lambda path, interface, fields, done: done({'PrimaryConnection': None})
        PanelNetwork._link(observer, {'State': state, 'PrimaryConnectionType': transport})
        return observer._publish.call_args.kwargs

    def test_active_transport_does_not_claim_internet_access(self):
        for state in (50, 60, 70):
            for transport, kind in [('802-11-wireless', 'wifi'), ('802-3-ethernet', 'ethernet')]:
                self.assertEqual(self.snapshot(state, transport), dict(status='active', kind=kind))

    def test_timeout_retries_until_a_complete_snapshot(self):
        observer = Mock()
        for state, transport in [(None, None), (70, None), (None, '802-3-ethernet')]:
            PanelNetwork._link(observer, dict(State=state, PrimaryConnectionType=transport))
            observer._retry.start.assert_called_once_with()
            observer._retry.reset_mock()
        for state, transport in [(70, '802-3-ethernet'), (20, '')]:
            PanelNetwork._link(observer, dict(State=state, PrimaryConnectionType=transport))
            observer._retry.stop.assert_called_once_with()
            observer._retry.start.assert_not_called()
            observer._retry.reset_mock()

    def test_unchanged_route_returns_without_a_bus_signal(self):
        app = QCoreApplication.instance() or QCoreApplication([])
        loop = QEventLoop()

        class QuietLink(PanelNetwork):
            def watch(self, active):
                self._bus = Mock()

            def _refresh(self):
                self._link(dict(State=70, PrimaryConnectionType='802-3-ethernet'))
                loop.quit()

        observer = QuietLink(app)
        self.assertTrue(observer._retry.isSingleShot())
        self.assertEqual(observer._retry.interval(), 2000)
        observer._retry.setInterval(10)
        observer._link(dict(State=None, PrimaryConnectionType=None))
        self.assertNotIn('kind', observer.view)
        guard = QTimer(loop, singleShot=True)
        guard.timeout.connect(loop.quit)
        guard.start(1000)
        loop.exec()
        self.assertEqual(observer.view, dict(status='active', kind='ethernet'))
        self.assertFalse(observer._retry.isActive())
        self.assertEqual(observer._timer.interval(), 30000)

    def test_only_valid_percentages_reach_the_panel(self):
        observer = Mock()
        for strength in (0, 42, 100, -1, 101, True, '80', None):
            PanelNetwork._signal(observer, {'Strength': strength}, {'/device', '/point'})
            expected = dict(status='active', kind='wifi')
            if type(strength) is int and strength in (0, 42, 100):
                expected['strength'] = strength
            self.assertEqual(observer._publish.call_args.kwargs, expected)

    def test_ambiguous_devices_do_not_select_a_signal(self):
        observer = Mock()
        PanelNetwork._devices(observer, {'Devices': ['/a', '/b']})
        observer.read_properties.assert_not_called()
        observer._signal.assert_called_once_with({}, set())

    def test_missing_and_transitional_links_hide_the_symbol(self):
        for state in (None, 0, 10, 20, 30, 40):
            self.assertEqual(self.snapshot(state, '802-11-wireless'), dict(status='inactive'))
        for transport in (None, '', 'vpn', 'gsm'):
            self.assertEqual(self.snapshot(70, transport), dict(status='inactive'))


if __name__ == '__main__':
    unittest.main()
