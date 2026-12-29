"""A successful launcher can exit before the first GUI client connects."""
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_model import Launch
    from application_process import OwnedApplicationProcess
    from application_service import ApplicationService, LaunchSlot
    from desktop_catalog import EntryError


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.service = ApplicationService.__new__(ApplicationService)
        self.service.worker_request = Mock()
        self.leader = Mock(pid=42, start_ticks='90')
        self.leader.live.return_value = False
        self.proc = Mock(spec=OwnedApplicationProcess, pid=42, closed=False, reap_authorized=False, stop_deadline=None)
        self.proc.poll.return_value = 0
        self.proc.owns_session_member.return_value = True
        self.proc.sole_session_member.return_value = 53
        self.client = Mock(pid=53, start_ticks='98', generation='8')
        self.client.live.return_value = True
        self.service.identity = Mock(return_value=self.client)
        self.slot = LaunchSlot('app.desktop', 'one', 'App', identity=self.leader, spawned=True,
                               process=self.proc, state='starting', instance_generation='2')
        self.service.slots = {'one': self.slot}
        ticks = patch('application_service.process_start', return_value='90')
        self.ticks = ticks.start()
        self.addCleanup(ticks.stop)

    def follow(self):
        self.service.follow_window_process(self.slot)

    def test_only_the_pinned_client_can_bind_once(self):
        self.follow()
        self.follow()
        self.proc.sole_session_member.assert_called_once()
        self.assertIsNone(self.slot.exit_code())
        self.assertIsNone(self.service.match_process(54, '98'))
        self.assertIsNone(self.service.match_process(53, '99'))
        self.service.worker_request.assert_not_called()
        for _ in range(2):
            self.assertEqual(self.service.match_process(53, '98'), (self.slot, self.client))
        self.service.worker_request.assert_called_once_with('worker_register_process',
            instance_generation='2', pid=53, start_ticks='98', process_handle_generation='8')
        self.client.live.return_value = False
        self.assertIsNone(self.service.match_process(53, '98'))
        self.assertEqual(self.slot.exit_code(), 0)

    def test_no_proof_no_handoff(self):
        for attr, value in [('adopted', True), ('spawned', False), ('retired', True), ('dbus_name', 'a.b'),
                            ('desktop_action', 'Copy'), ('portal_sequence', 1), ('state', 'failed'),
                            ('instance_generation', None)]:
            with self.subTest(attr=attr), patch.object(self.slot, attr, value):
                self.follow()
                self.assertIsNone(self.slot.successor)
        for code in (-9, 7, None):
            self.proc.poll.return_value = code
            self.follow()
        self.proc.poll.return_value = 0
        for attr, value in [('closed', True), ('reap_authorized', True), ('stop_deadline', 1)]:
            with self.subTest(attr=attr), patch.object(self.proc, attr, value):
                self.follow()
                self.assertIsNone(self.slot.successor)
        self.ticks.return_value = '91'
        self.follow()
        self.proc.sole_session_member.assert_not_called()
        self.service.identity.assert_not_called()

    def test_no_second_chance_after_expiry_or_group_change(self):
        self.follow()
        self.proc.owns_session_member.return_value = False
        self.assertIsNone(self.service.match_process(53))
        self.proc.owns_session_member.return_value = True
        self.slot.bind_deadline = 0
        self.follow()
        self.assertEqual(self.slot.exit_code(), 0)
        self.assertIsNone(self.service.match_process(53))
        self.service.worker_request.assert_not_called()
        self.slot.close_identities()
        self.client.close.assert_called_once()

    def test_membership_must_survive_identity_capture(self):
        self.proc.owns_session_member.side_effect = [True, False]
        self.follow()
        self.client.close.assert_called_once()
        self.assertIsNone(self.slot.successor)

    def test_registration_failure_never_installs_the_child(self):
        self.follow()
        self.service.worker_request.side_effect = EntryError('no acknowledgement')
        with self.assertRaises(EntryError):
            self.service.match_process(53)
        self.assertFalse(self.slot.children)

    def test_normal_gui_exit_never_selects_a_background_helper(self):
        self.slot.had_mapped_window = True
        self.slot.children[53] = self.client
        self.slot.bound_windows.add('7')
        self.service.core_state = dict(windows=[dict(id=7, pid=42, mapped=True)])
        self.follow()
        self.assertIsNone(self.slot.successor)
        self.service.core_state = dict(windows=[dict(id=7, x11_owner=dict(pid=53), mapped=False)])
        self.follow()
        self.assertIsNone(self.slot.successor)
        self.service.core_state['windows'][0]['mapped'] = True
        self.follow()
        self.assertIs(self.slot.successor, self.client)
        self.proc.sole_session_member.assert_not_called()
        self.service.identity.assert_not_called()

    def test_only_a_mapped_bound_window_of_the_successor_can_end_the_startup_budget(self):
        self.follow()
        self.service.match_process(53)
        self.slot.bound_windows.add('7')
        window = dict(id=7, mapped=True, backend='wayland', pid=53, launch_instance_generation='2')
        self.assertTrue(self.slot.successor_window(window))
        for delta in (dict(id=8), dict(mapped=False), dict(launch_instance_generation='1'),
                      dict(pid=54), dict(backend='x11'), dict(backend='x11', x11_owner=dict(pid=54))):
            self.assertFalse(self.slot.successor_window({**window, **delta}))
        self.assertTrue(self.slot.successor_window(dict(window, backend='x11', x11_owner=dict(pid=53))))
        self.slot.close_identities()
        self.client.close.assert_called_once()
        self.assertFalse(self.slot.following())

    def test_grouping_requires_matching_process_declaration_and_core_binding(self):
        record = Launch(42, '90', 'app.desktop', 'one', 'App', ('editor',))
        for backend in ('wayland', 'x11'):
            window = dict(backend=backend, pid=53, app_id='editor', launch_instance_generation='2')
            if backend == 'x11':
                self.assertFalse(record.matches(window, (53, '2')))
                window['x11_owner'] = dict(pid=53)
            self.assertTrue(record.matches(window, (53, '2')))
            self.assertFalse(record.matches(window, (54, '2')))
            self.assertFalse(record.matches(window, (53, '3')))
            self.assertFalse(record.matches(dict(window, app_id='other'), (53, '2')))


class OwnedProcessTests(unittest.TestCase):
    def test_only_the_original_waitable_session_and_group_qualify(self):
        proc = OwnedApplicationProcess(SimpleNamespace(pid=42), reap_authorized=False)
        proc.returncode = 0
        with patch('os.getsid', return_value=42) as sid, patch('os.getpgid', return_value=42) as group, \
                patch('os.waitid', return_value=object()) as status:
            self.assertTrue(proc.owns_session_member(53))
            self.assertFalse(proc.owns_session_member(42))
            group.return_value = 53
            self.assertFalse(proc.owns_session_member(53))
            group.return_value = 42
            sid.side_effect = [42, 53]
            self.assertFalse(proc.owns_session_member(53))
            sid.side_effect = None
            status.side_effect = ChildProcessError()
            self.assertFalse(proc.owns_session_member(53))
            status.side_effect = None
            proc.reap_authorized = True
            self.assertFalse(proc.owns_session_member(53))

    def test_ambiguous_group_is_not_a_successor(self):
        proc = OwnedApplicationProcess(SimpleNamespace(pid=42), reap_authorized=False)
        entries = [SimpleNamespace(name=str(pid)) for pid in (42, 53, 54)]
        with patch('os.scandir') as scan, patch('os.getpgid', return_value=42):
            scan.return_value.__enter__.return_value = entries
            self.assertIsNone(proc.sole_session_member())

    def test_exit_between_polls_never_reaps_before_authorization(self):
        child = subprocess.Popen(['/bin/true'], start_new_session=True)
        proc = OwnedApplicationProcess(child, reap_authorized=False)
        try:
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
            proc.maintain()
            self.assertIsNone(proc.stop_deadline)
            self.assertEqual(proc.poll(), 0)
            self.assertIsNone(proc.sole_session_member())
            self.assertFalse(proc.finish())
            self.assertFalse(proc.closed)
        finally:
            proc.reap_authorized = True
            proc.finish()
        self.assertTrue(proc.closed)
