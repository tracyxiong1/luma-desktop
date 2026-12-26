import os
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from validation import _queued_portal_packet, unix_socket_inode


class SocketInodeTests(unittest.TestCase):
    def test_signed_and_unsigned_formats_refer_to_the_same_inode(self):
        for value, expected in [('-2147483648', 2147483648), ('-1898364405', 2396602891),
                                ('-1', 4294967295), ('0', 0), ('2147483647', 2147483647),
                                ('2396602891', 2396602891), ('4294967296', 4294967296)]:
            with self.subTest(value=value):
                self.assertEqual(unix_socket_inode(value), expected)
        with self.assertRaises(ValueError):
            unix_socket_inode('-2147483649')

    def test_only_the_correct_peer_receive_queue_counts(self):
        ignored = ['', 'u_seq ESTAB', 'u_str ESTAB 1 0 * 22 * 77',
                   'u_seq LISTEN 1 64 * 22 * 77', 'u_seq ESTAB 0 768 * 22 * 77',
                   'u_seq ESTAB 8 0 * 77 * 22', 'u_seq ESTAB 8 0 /named path 22 * 77']
        self.assertFalse(_queued_portal_packet(ignored, 77))
        self.assertTrue(_queued_portal_packet([*ignored, 'u_seq ESTAB 3 0 * 22 * 77'], 77))
        self.assertTrue(_queued_portal_packet(['u_seq ESTAB 3 0 * -1898364404 * -1898364405'], 2396602891))

    def test_kernel_descriptor_identity_matches_both_representations(self):
        sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with sender, receiver:
            inode = os.fstat(sender.fileno()).st_ino
            self.assertEqual(os.readlink(f'/proc/self/fd/{sender.fileno()}'), f'socket:[{inode}]')
            self.assertEqual(unix_socket_inode(str(inode)), inode)
            if (1 << 31) <= inode < (1 << 32):
                self.assertEqual(unix_socket_inode(str(inode - (1 << 32))), inode)
