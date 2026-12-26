"""Exercise the session's live process check without inspecting other clients."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_model import process_start


class ProcessStart(unittest.TestCase):
    def setUp(self):
        self.pid = os.getpid()
        self.prefix = str(self.pid).encode() + b' (a) b\n\xff()) S ' + b'0 ' * 18

    def test_current_process_returns_field_22_and_closes_fds(self):
        expected = Path('/proc/self/stat').read_bytes().rsplit(b') ', 1)[1].split()[19].decode()
        before = set(os.listdir('/proc/self/fd'))
        for pid in (self.pid, str(self.pid)):
            self.assertEqual(process_start(pid), expected)
        self.assertEqual(set(os.listdir('/proc/self/fd')), before)

    def test_binary_comm_and_live_recheck(self):
        with patch('application_model.os.read', side_effect=[
                self.prefix + b'123 42 0\n', self.prefix + b'987 42 0\n']):
            self.assertEqual(process_start(self.pid), '123')
            self.assertEqual(process_start(self.pid), '987')

    def test_invalid_records_and_process_exit_fail_closed(self):
        before = set(os.listdir('/proc/self/fd'))
        for record in (b'', b'1' + self.prefix + b'5\n', self.prefix + b'\n', self.prefix + b'123',
                       self.prefix + b'-1 0\n', self.prefix + b'\xff\n', self.prefix + b'7 ' * 8192 + b'\n',
                       ProcessLookupError()):
            with patch('application_model.os.read', side_effect=[record]):
                self.assertIsNone(process_start(self.pid))
        self.assertEqual(set(os.listdir('/proc/self/fd')), before)

    def test_foreign_owner_is_rejected_before_reading(self):
        with patch('application_model.os.fstat', return_value=SimpleNamespace(st_uid=os.getuid() + 1)), \
                patch('application_model.os.read') as read:
            self.assertIsNone(process_start(self.pid))
            read.assert_not_called()

    def test_only_ascii_decimal_pids_can_address_proc(self):
        with patch('application_model.os.open') as opened:
            for pid in ('', 'self', '../self', '/proc/self', '１２', -1, None):
                self.assertIsNone(process_start(pid))
            opened.assert_not_called()
