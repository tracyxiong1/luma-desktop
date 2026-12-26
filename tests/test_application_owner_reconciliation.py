"""X11 ownership maintenance between application-service snapshot polls."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_service import ApplicationService


class OwnerReconciliationTests(unittest.TestCase):
    def setUp(self):
        service = self.service = ApplicationService.__new__(ApplicationService)
        service.worker_control = object()
        service.worker_generation = '1'
        service.worker_failed = False
        service.window_owners, service.owner_processes, service.owner_failures = {}, {}, {}
        service.pending_window_owner = None
        window = dict(id='2', backend='x11', window_generation='3', x11_id=4, xwayland_generation='5')
        service.core_state = dict(windows=[dict(backend='wayland'), window])
        self.key = service.owner_window_key(window)

    def test_idle_maintenance_skips_scan_without_skipping_discovery(self):
        service = self.service
        with patch.object(service, 'live_owner_keys', wraps=service.live_owner_keys) as scan:
            service.reconcile_window_owners()
            scan.assert_not_called()
        with patch.object(service, 'bind_x11_window_owner') as bind:
            service.bind_x11_window_owners()
            bind.assert_called_once_with(self.key)
        service.owner_failures[self.key] = (1, 100)
        service.core_state['windows'].clear()
        service.reconcile_window_owners()
        self.assertEqual(service.owner_failures, {})

    def test_poll_can_add_an_owner_that_needs_immediate_retirement(self):
        service = self.service

        def completed():
            service.window_owners[self.key] = SimpleNamespace(process_key=('gone', '1'))

        with patch.object(service, 'poll_pending_window_owner', completed), \
                patch.object(service, 'retire_window_owner', return_value=True) as retire:
            service.reconcile_window_owners()
            retire.assert_called_once_with(self.key)
