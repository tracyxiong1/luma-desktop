"""Launcher handover validation, independent of any display or release store."""
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from capture_recovery import CaptureRecovery, SourceFailure


class CaptureRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.owner = Mock(source_epoch='1'*32, peer_id=15)
        channel, self.core = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.core.settimeout(1)
        self.control = CaptureRecovery(channel, self.owner)
        self.addCleanup(self.control.close)
        self.addCleanup(self.core.close)
        self.before = dict(source_epoch=self.owner.source_epoch, supervisor_peer_id=15,
                           supervisor_pid=os.getpid(), phase='fenced', delivery='control',
                           marker_down=False, changing_layout=False, allows_input=False,
                           terminal_count=3, expected_terminal=3, capture_replacing=True, owner_peer_id=4)
        self.after = dict(self.before, source_epoch='2'*32, owner_peer_id=None, capture_replacing=False,
                          capture_frame_required=True, capture_frame_generation=0, capture_gateway_pid=None,
                          expected_terminal=None, browser_lease=None)

    def reply(self, op, state):
        self.core.send(json.dumps(dict(op=op, status='accepted', remote_input=state)).encode())

    def request(self, expected, fd=None):
        packet, fds, flags, _ = socket.recv_fds(self.core, 1024, 2)
        for received in fds:
            self.addCleanup(os.close, received)
        self.assertEqual(flags, 0)
        self.assertEqual(json.loads(packet), dict(supervisor_peer_id=15, **expected))
        self.assertEqual(len(fds), int(fd is not None))
        if fd is not None:
            self.assertTrue(os.path.samestat(os.fstat(fd), os.fstat(fds[0])))

    def test_change_epoch_only_after_retirement_and_confirmed_frame_fd(self):
        self.control.permit_gateway(42, -1)  # first generation uses its existing protocol
        self.reply('retire', self.before)
        terminal = self.control.retire()
        self.request(dict(op='retire', source_epoch='1'*32))
        self.assertEqual(terminal, 3)
        self.owner.status.return_value = self.before
        self.assertFalse(self.control.drained(terminal, None))
        self.owner.status.return_value = dict(self.before, owner_peer_id=None)
        self.assertTrue(self.control.drained(terminal, None))
        self.reply('bind', self.after)
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as frame:
            self.control.bind(frame, '2'*32, terminal)
            self.request(dict(op='bind', source_epoch='1'*32, next_source='2'*32), frame.fileno())
        self.assertEqual(self.owner.source_epoch, '2'*32)
        self.reply('gateway', dict(self.after, capture_gateway_pid=os.getpid()))
        pidfd = os.pidfd_open(os.getpid())
        self.addCleanup(os.close, pidfd)
        self.control.permit_gateway(os.getpid(), pidfd)
        self.request(dict(op='gateway', gateway_pid=os.getpid(), source_epoch='2'*32), pidfd)
        self.owner.close.assert_not_called()

    def test_no_retirement_on_unconfirmed_boundary(self):
        for change in (dict(terminal_count=2), dict(source_epoch='2'*32), dict(supervisor_pid=-1),
                       dict(supervisor_peer_id=16), dict(allows_input=True), dict(delivery='host'),
                       dict(phase='active'), dict(changing_layout=True), dict(marker_down=True),
                       dict(capture_replacing=False)):
            self.reply('retire', dict(self.before, **change))
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.control.retire()
        self.owner.status.return_value = dict(self.before, terminal_count=4, owner_peer_id=None)
        with self.assertRaises(RuntimeError):
            self.control.drained(3, None)

    def test_lost_or_ambiguous_bind_ack_closes_original_supervisor(self):
        for change in (dict(source_epoch='1'*32), dict(terminal_count=4), dict(owner_peer_id=4),
                       dict(browser_lease='old'), dict(capture_frame_generation=1),
                       dict(capture_frame_required=False), dict(capture_gateway_pid=42), None):
            if change is None:
                self.core.shutdown(socket.SHUT_WR)
            else:
                self.reply('bind', dict(self.after, **change))
            self.owner.close.reset_mock()
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.control.bind(self.core, '2'*32, 3)
            self.request(dict(op='bind', source_epoch='1'*32, next_source='2'*32), self.core.fileno())
            self.owner.close.assert_called_once_with()
            self.assertEqual(self.owner.source_epoch, '1'*32)
            self.assertFalse(self.control.rebound)

    def test_incompatible_gateway_ack_is_fatal(self):
        self.control.rebound = True
        self.reply('gateway', dict(self.after, source_epoch='1'*32, capture_gateway_pid=43))
        with self.assertRaises(SourceFailure):
            self.control.permit_gateway(42, self.core.fileno())

    def test_pin_endpoint_and_preserve_unrelated_replacements(self):
        with TemporaryDirectory() as root, socket.socket(socket.AF_UNIX) as old, socket.socket(socket.AF_UNIX) as new:
            path = Path(root)/'rfb.sock'
            old.bind(str(path))
            info = path.lstat()
            identity = dict(rfb_socket_dev=info.st_dev, rfb_socket_inode=info.st_ino)
            self.control.track(path, identity)
            path.rename(path.with_name('original'))
            for kind in ('socket', 'symlink', 'file'):
                if kind == 'socket':
                    new.bind(str(path))
                elif kind == 'symlink':
                    path.symlink_to('original')
                else:
                    path.touch()
                before = path.lstat()
                with self.subTest(kind=kind), self.assertRaises(SourceFailure):
                    self.control.remove_retired(path, identity)
                self.assertTrue(os.path.samestat(path.lstat(), before))
                path.unlink()
            path.with_name('original').rename(path)
            self.control.remove_retired(path, identity)
            self.assertFalse(path.exists())
            self.control.close()
