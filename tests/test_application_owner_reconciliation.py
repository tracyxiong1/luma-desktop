"""Window ownership and activation between application-service snapshot polls."""
from concurrent.futures import Future
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_service import ApplicationService
    from application_model import Launch
    from desktop_catalog import EntryError
    from native_window_owners import NativeWindowOwner, verify_service


class ForwardedActivationTests(unittest.TestCase):
    def begin(self):
        self.app = dict(id='org.example.Service', owner=':1.8')
        self.request = dict(launch_id='2', window='4', application=self.app)
        window = dict(id=4, client_generation='5', pid=73, gtk_application=self.app, mapped=True,
                      backend='wayland', role='application', buffer=dict(width=300, height=200))
        self.owner = NativeWindowOwner('4', '5', '7',
            SimpleNamespace(pid=73, start_ticks='88', live=Mock(return_value=True)))
        self.service = ApplicationService.__new__(ApplicationService)
        self.service.core_state = dict(launch_intents=dict(service_activation=self.request), windows=[window])
        self.service.native_owners = {('4', '5'): self.owner}
        self.service.service_activation = self.service.last_service_launch = None
        self.service.worker_request = Mock()
        self.service.audit = Mock()
        self.service.bus_jobs = Mock()
        self.job = self.service.bus_jobs.submit.return_value = Future()
        self.service.environment = {}
        with patch('native_window_owners.bus_command', return_value=('busctl', 'test')):
            self.service.confirm_service_activation(2)
            self.service.confirm_service_activation(2)
        self.service.bus_jobs.submit.assert_called_once()
        self.service.worker_request.assert_not_called()

    def resolve(self, **changes):
        fields = dict(pid=73, start='88', name='org.example.Service', owner=':1.8', deadline=float('inf'))
        self.job.set_result(SimpleNamespace(**{**fields, **changes}))
        self.service.confirm_service_activation(2)

    def test_only_original_live_binding_can_answer_once(self):
        self.begin()
        self.resolve()
        self.service.confirm_service_activation(2)
        self.service.worker_request.assert_called_once_with('worker_confirm_service_activation',
            launch_id='2', window='4', owner_binding='7', bus_app_id='org.example.Service', bus_owner=':1.8')
        self.service.bus_jobs.submit.assert_called_once()

    def test_stale_proof_is_discarded(self):
        for changes in [dict(pid=74), dict(start='89'), dict(name='org.example.Other'), dict(owner=':1.9'),
                        dict(deadline=0)]:
            with self.subTest(changes=changes):
                self.begin()
                self.resolve(**changes)
                self.service.worker_request.assert_not_called()

    def test_changed_focus_or_closed_window_discards_pending_result(self):
        for change in ('focus', 'close', 'exit'):
            with self.subTest(change=change):
                self.begin()
                if change == 'focus':
                    self.service.core_state['launch_intents'].clear()
                elif change == 'close':
                    self.service.native_owners.clear()
                else:
                    self.owner.identity.live.return_value = False
                self.resolve()
                self.service.worker_request.assert_not_called()

    def test_bus_check_never_activates_a_missing_owner(self):
        with patch('native_window_owners.prepare_activation') as prepare:
            proof = verify_service('test', 'org.example.Service', ':1.8', 91)
            prepare.assert_called_once_with('test', 'org.example.Service', expected_owner=':1.8', deadline=91)
            proof.check_owner.assert_called_once_with()


class ReparentedWindowTests(unittest.TestCase):
    def check_orphan(self, *, sid=42, leader_sid=42, live=True, **changes):
        service = ApplicationService.__new__(ApplicationService)
        leader = SimpleNamespace(pid=42, start_ticks='88', live=Mock(side_effect=[True, live]))
        slot = SimpleNamespace(identity=leader, children={}, instance_generation='4',
                               spawned=True, adopted=False, dbus_name=None)
        vars(slot).update(changes)
        client = SimpleNamespace(pid=81, start_ticks='97', generation='3',
                                 live=Mock(return_value=True), close=Mock())
        service.identity = Mock(return_value=client)
        service.worker_request = Mock()
        # The intermediate process exited. /proc now reports PID 1 as parent.
        stat = '81 (editor) S 1 81 ' + str(sid) + ' 0' * 15 + ' 97'
        with patch.object(Path, 'read_text', return_value=stat), \
                patch('os.getsid', side_effect={42: leader_sid, 81: sid}.__getitem__):
            found = service.descendant_identity(slot, 81)
        if found:
            self.assertIs(found, client)
            self.assertIs(slot.children[81], client)
            client.close.assert_not_called()
            service.worker_request.assert_called_once()
        else:
            self.assertFalse(slot.children)
            client.close.assert_called_once()
            service.worker_request.assert_not_called()
        return found

    def test_orphan_in_own_launch_session_survives_parent_exit(self):
        self.assertIsNotNone(self.check_orphan())

    def test_session_evidence_requires_the_original_live_exec_leader(self):
        for change in (dict(sid=81), dict(leader_sid=3), dict(live=False), dict(spawned=False),
                       dict(adopted=True), dict(dbus_name='org.example.Service')):
            with self.subTest(change=change):
                self.assertIsNone(self.check_orphan(**change))


class BusWindowIdentityTests(unittest.TestCase):
    def setUp(self):
        self.service = ApplicationService.__new__(ApplicationService)
        self.slot = SimpleNamespace(dbus_name='org.example.Editor', retired=False, instance_generation='9',
            identity=SimpleNamespace(pid=42, start_ticks=88, live=lambda: True),
            process=SimpleNamespace(owner=':1.95', disconnected=False))
        self.service.slots = {'one': self.slot}
        self.hint = dict(id='org.example.Editor', owner=':1.95')

    def test_gtk_alias_requires_the_actual_live_service(self):
        match = self.service.match_process
        self.assertIs(match(42, 88, 'editor', gtk_application=self.hint)[0], self.slot)
        self.assertIs(match(42, 88, self.slot.dbus_name)[0], self.slot)
        for pid, ticks, hint in [(43, 88, self.hint), (42, 87, self.hint), (42, 88, None),
                                 (42, 88, dict(self.hint, id='org.example.Other')),
                                 (42, 88, dict(self.hint, owner=':1.96'))]:
            self.assertIsNone(match(pid, ticks, 'editor', gtk_application=hint))
        self.slot.process.disconnected = True
        self.assertIsNone(match(42, 88, 'editor', gtk_application=self.hint))

    def test_ambiguous_shared_process_does_not_choose_the_first_service(self):
        self.service.slots['two'] = SimpleNamespace(**{**vars(self.slot), 'dbus_name': 'org.example.Other'})
        with self.assertRaises(EntryError):
            self.service.match_process(42, 88, 'org.example.Other', gtk_application=self.hint)

    def test_grouping_uses_only_a_core_bound_surface(self):
        record = Launch(42, '88', 'org.example.Editor.desktop', 'one', 'Editor',
                        (self.slot.dbus_name,), x11_instance_generation='9')
        window = dict(pid=42, backend='wayland', app_id='editor', gtk_application=self.hint)
        self.assertFalse(record.matches(window))
        self.assertFalse(record.matches(dict(window, launch_instance_generation='8')))
        self.assertTrue(record.matches(dict(window, launch_instance_generation='9')))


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
