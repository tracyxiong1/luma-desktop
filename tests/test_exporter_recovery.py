"""T16 must distinguish a real exporter rebind from a gateway retry or Core restart."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import runpy
import signal
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from remote_exporter import mapped_libraries
    verify = runpy.run_path(str(SCRIPTS/'verify-exporter-recovery.py'))


class ExporterMappings(unittest.TestCase):
    def test_spaces_non_ascii_and_deleted_objects_keep_their_full_path(self):
        maps = """001-002 r--p 0000 08:0a 10 /缓存 directory/libvncserver.so.1
002-003 r-xp 1000 08:0a 10 /缓存 directory/libvncserver.so.1
003-004 r--p 0000 08:0a 11 /libvnc fixtures/libX11.so.6
004-005 r--p 0000 08:0a 12 /elsewhere/libvncserver.so.1 (deleted)
005-006 rw-p 0000 00:00 0
"""
        expected = {'/缓存 directory/libvncserver.so.1', '/elsewhere/libvncserver.so.1 (deleted)'}
        self.assertEqual(mapped_libraries(maps, ('libvnc',)), expected)
        self.assertEqual(mapped_libraries(maps, ('libvnc', 'libX11')), expected | {'/libvnc fixtures/libX11.so.6'})


class ExporterRecovery(unittest.TestCase):
    def setUp(self):
        self.before = dict(recover_exporter=True, host_backend='headless', session_status='running',
            shell_status='running', core_recovery={'generation': 1}, runtime='runtime', run_directory='run',
            session_pid=100, compositor_pid=101, shell_pid=102, demo_pid=103, dbus_pid=104,
            remote_input_source='first', remote_exporter_restarts=0, remote_restarts=0,
            remote_exporter={'pid': 105}, remote={'pid': 106})
        self.next = dict(self.before, remote_input_source='second', remote_exporter_restarts=1,
            remote_restarts=1, remote_status='running', remote_exporter_recovery_error=None,
            remote_exporter_exit_code=-signal.SIGKILL, remote_pids=[107, 108],
            remote_exporter=dict(pid=107, start_ticks='123', source_epoch='second'),
            remote=dict(pid=108, exporter_pid=107, exporter_start_ticks='123', source_epoch='second'))
        self.previous = dict(source_epoch='first', owner_peer_id=2, owner_generation=1, lease_generation=1,
                             expected_terminal=1, browser_lease='old', supervisor_peer_id=1)
        self.fenced = dict(source_epoch='second', owner_pid=108, capture_gateway_pid=108, supervisor_pid=100,
            supervisor_peer_id=1, owner_peer_id=3, owner_generation=2, lease_generation=1, phase='fenced',
            allows_input=False, blocked_reason=None, capture_replacing=False, capture_frame_required=True,
            capture_frame_generation=0, terminal_count=1, expected_terminal=None, browser_lease=None)
        self.active = dict(self.fenced, phase='active', delivery='control', allows_input=True,
            browser_lease='new', lease_owner_generation=2, lease_generation=2, previous_terminal=1,
            expected_terminal=2, capture_frame_generation=1)

    def test_explicit_opt_in_required(self):
        with patch.object(sys, 'argv', ['verify-exporter-recovery.py']), redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit) as error:
            verify['main']()
        self.assertEqual(error.exception.code, 2)

    def test_process_and_source_replacement_preserves_original_desktop(self):
        verify['check_transition'](self.before, self.next)
        for change in (dict(recover_exporter=False), dict(core_recovery={'generation': 2}), dict(demo_pid=120),
                       dict(shell_pid=121), dict(compositor_pid=122), dict(remote_exporter_restarts=0),
                       dict(remote_restarts=0), dict(remote_exporter_exit_code=0), dict(remote_pids=[107]),
                       dict(remote_input_source='first'), dict(remote=dict(self.next['remote'], pid=106)),
                       dict(remote=dict(self.next['remote'], exporter_start_ticks='124')),
                       dict(remote_exporter=dict(self.next['remote_exporter'], source_epoch='first'))):
            with self.subTest(fields=change), self.assertRaises(AssertionError):
                verify['check_transition'](self.before, dict(self.next, **change))

    def test_rebinding_requires_old_lease_retired_and_no_input(self):
        verify['check_fence'](self.previous, self.fenced, self.next)
        for change in (dict(phase='active'), dict(allows_input=True), dict(source_epoch='first'),
                       dict(owner_peer_id=2), dict(owner_generation=1), dict(terminal_count=0),
                       dict(terminal_count=2), dict(browser_lease='old'), dict(capture_replacing=True),
                       dict(capture_frame_required=False), dict(capture_gateway_pid=106),
                       dict(lease_generation=2), dict(supervisor_peer_id=4)):
            with self.subTest(fields=change), self.assertRaises(AssertionError):
                verify['check_fence'](self.previous, dict(self.fenced, **change), self.next)

    def test_first_full_frame_and_new_browser_authorization_are_required(self):
        verify['check_authorized'](self.previous, self.fenced, self.active)
        for change in (dict(phase='fenced'), dict(browser_lease='old'), dict(lease_generation=1),
                       dict(previous_terminal=0), dict(expected_terminal=1), dict(owner_generation=1),
                       dict(capture_frame_generation=0), dict(capture_frame_required=False),
                       dict(lease_owner_generation=1), dict(source_epoch='first'), dict(owner_pid=106)):
            with self.subTest(fields=change), self.assertRaises(AssertionError):
                verify['check_authorized'](self.previous, self.fenced, dict(self.active, **change))

    def test_budget_exhaustion_and_identity_mismatch_cannot_substitute_for_each_other(self):
        for error, reason, count in (('restart_limit', 'exporter_exited', 2),
                                     ('socket_identity_mismatch', 'source_identity_mismatch', 0)):
            before = dict(self.before, remote_exporter_restarts=count)
            state = dict(before, remote_status='source_blocked', remote=None,
                         remote_exporter_recovery_error=error, remote_exporter_exit_code=-signal.SIGKILL)
            lease = dict(source_epoch='first', phase='blocked', blocked_reason=reason, allows_input=False)
            verify['check_blocked'](before, state, lease, error)
            for change in (dict(remote_restarts=1), dict(remote={'pid': 111}), dict(remote_input_source='new'),
                           dict(remote_status='running'), dict(remote_exporter_recovery_error=None)):
                with self.subTest(error=error, fields=change), self.assertRaises(AssertionError):
                    verify['check_blocked'](before, dict(state, **change), lease, error)
            for change in (dict(phase='fenced'), dict(allows_input=True), dict(blocked_reason='session_shutdown')):
                with self.subTest(error=error, fields=change), self.assertRaises(AssertionError):
                    verify['check_blocked'](before, state, dict(lease, **change), error)
