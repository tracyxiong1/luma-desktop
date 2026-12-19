"""Exercise the Documents reply barrier without starting a desktop."""
import array
import os
from pathlib import Path
import socket
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from portal_document_receipts import DOCUMENTS, ERROR, STORE, Packet, Receipts, receive


class ReceiptTests(unittest.TestCase):
    def pair(self):
        streams = socket.socketpair()
        for stream in streams:
            self.addCleanup(stream.close)
            stream.settimeout(1)
        return streams

    def setUp(self):
        child, self.worker = self.pair()
        bus, self.client = self.pair()
        self.state = Receipts(child, bus)

    def packet(self, kind, serial, fields, flags=0):
        raw = bytearray(struct.pack('<BBBBIII', 108, kind, flags, 1, 0, serial, 0))
        packet = Packet(raw, array.array('i'))
        packet.fields = fields
        return packet

    def start(self, sender=':1.2', flags=0):
        self.state.incoming(self.packet(1, 10, {2: DOCUMENTS, 3: 'AddFull', 7: sender}, flags))

    def write(self, serial):
        self.state.outgoing(self.packet(1, serial, {2: STORE, 3: 'Set', 6: ':1.7'}, 1))
        request = receive(self.client)
        self.assertFalse(request.raw[2] & 1)
        self.assertEqual(request.serial, serial)

    def response(self, sender=':1.2'):
        self.state.outgoing(self.packet(2, 30, {5: 10, 6: sender}))

    def ack(self, serial, kind=2, sender=':1.7'):
        self.state.incoming(self.packet(kind, 45, {5: serial, 7: sender}))

    def test_early_failure_waits_for_entire_batch_and_is_not_erased_by_success(self):
        self.start()
        self.write(20)
        self.ack(20, 3)
        self.write(21)
        self.response()
        self.assertIsNotNone(self.state.response)
        self.ack(21)
        failed = receive(self.client)
        self.assertEqual((failed.kind, failed.serial), (3, 30))
        self.assertEqual(failed.fields, {4: ERROR+'Failed', 5: 10, 6: ':1.2'})

    def test_same_serial_from_different_client_and_wrong_store_owner(self):
        self.start()
        self.start(':1.3')
        self.write(20)
        self.response(':1.3')
        self.assertEqual(receive(self.client).kind, 2)
        self.response()
        self.ack(20, sender=':1.8')
        self.assertIn(20, self.state.pending)
        self.ack(20)
        self.assertEqual(receive(self.client).kind, 2)
        self.assertEqual(self.state.active, (':1.3', 10))
        self.response(':1.3')
        self.assertIsNone(self.state.active)

    def test_silent_request_does_not_block_next_client(self):
        self.start(flags=1)
        self.start(':1.3')
        self.response()
        self.assertEqual(self.state.active, (':1.3', 10))
        self.response(':1.3')
        self.assertIsNone(self.state.active)

    def test_passed_fd_remains_usable_and_is_closed_by_sender(self):
        left, right = self.pair()
        packet = self.packet(1, 22, {})
        fd = os.open('/dev/null', os.O_RDONLY)
        packet.files.append(fd)
        packet.send(left)
        with self.assertRaises(OSError):
            os.fstat(fd)
        forwarded = receive(right)
        self.addCleanup(forwarded.close)
        self.assertEqual(len(forwarded.files), 1)
        self.assertEqual(os.read(forwarded.files[0], 1), b'')
        self.assertFalse(os.get_inheritable(forwarded.files[0]))
