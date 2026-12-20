"""Only a known active primary transport should appear in the menu bar."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'shell'))
from panel_network import PanelNetwork


class PanelLink(unittest.TestCase):
    def snapshot(self, state, transport):
        observer = Mock()
        PanelNetwork._link(observer, {'State': state, 'PrimaryConnectionType': transport})
        return observer._publish.call_args.kwargs

    def test_active_transport_does_not_claim_internet_access(self):
        for state in (50, 60, 70):
            for transport, kind in [('802-11-wireless', 'wifi'), ('802-3-ethernet', 'ethernet')]:
                self.assertEqual(self.snapshot(state, transport), dict(status='active', kind=kind))

    def test_missing_and_transitional_links_hide_the_symbol(self):
        for state in (None, 0, 10, 20, 30, 40):
            self.assertEqual(self.snapshot(state, '802-11-wireless'), dict(status='inactive'))
        for transport in (None, '', 'vpn', 'gsm'):
            self.assertEqual(self.snapshot(70, transport), dict(status='inactive'))


if __name__ == '__main__':
    unittest.main()
