"""GTK and DBusMenu must check the bus PID and any X11 process binding."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch


class MenuOwnerTests(unittest.TestCase):
    def setUp(self):
        path = str(Path(__file__).resolve().parents[1]/'scripts')
        modules = {'gi': Mock(), 'gi.repository': SimpleNamespace(GLib=Mock(), Gio=Mock()),
                   'x11_client_identity': None}
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.object(sys, 'path', [path, *sys.path]))
        sys.modules.pop('gtk_menu_worker', None)
        sys.modules.pop('dbus_menu_worker', None)
        from dbus_menu_worker import verified_exporter
        self.verify = verified_exporter
        self.bus = Mock()
        self.bus.call_sync.return_value.unpack.return_value = (7,)
        self.endpoint = dict(bus=':1.42', pid=7)

    def test_wayland_requires_live_bus_pid_without_x11_module(self):
        self.assertTrue(self.verify(self.bus, self.endpoint))
        self.bus.call_sync.return_value.unpack.return_value = (8,)
        self.assertFalse(self.verify(self.bus, self.endpoint))
        self.assertEqual(self.bus.call_sync.call_count, 2)

    def test_x11_keeps_start_tick_check_after_bus_pid(self):
        lookup = Mock(side_effect=['41', '42', ValueError()])
        module = SimpleNamespace(process_start_ticks=lookup, X11IdentityError=ValueError)
        endpoint = dict(self.endpoint, start_ticks='41')
        with patch.dict(sys.modules, {'x11_client_identity': module}):
            self.assertTrue(self.verify(self.bus, endpoint))
            self.assertFalse(self.verify(self.bus, endpoint))
            self.assertFalse(self.verify(self.bus, endpoint))
            self.bus.call_sync.return_value.unpack.return_value = (8,)
            self.assertFalse(self.verify(self.bus, endpoint))
        self.assertEqual(lookup.call_count, 3)
        lookup.assert_called_with(7)
