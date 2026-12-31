"""Bounded gateway framing must work without optional host site packages."""
from pathlib import Path
import socket
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages'


def wire(payload, mask, opcode=0x82):
    size = len(payload)
    if size >= 65536:
        length = struct.pack('!BQ', 255, size)
    elif size >= 126:
        length = struct.pack('!BH', 254, size)
    else:
        length = bytes([128 | size])
    return (bytes([opcode]) + length + mask +
            bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


@unittest.skipUnless((RUNTIME/'websockify/__init__.py').is_file(), 'requires the prepared remote runtime')
class GatewayFrames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            import transport
        cls.transport = transport

    def test_gateway_imports_without_site_packages(self):
        subprocess.run(['/usr/bin/python3', '-BS', '-Werror::UserWarning:websockify.websocket',
                        'remote/gateway.py', '--help'],
                       cwd=ROOT, check=True, stdout=subprocess.DEVNULL, timeout=10)

    def test_binary_payload_and_header_boundaries(self):
        channel = self.transport.BoundedWebSocket()
        mask = bytes([255, 0, 80, 33])
        for n in (0, 1, 2, 3, 4, 5, 9, 30, 44, 125, 126, 127, 3840, 65535, 65536):
            with self.subTest(length=n):
                body = bytes(i % 256 for i in range(n))
                frame = wire(body, mask)
                self.assertIsNone(channel._decode_hybi(frame[:-1]))
                self.assertEqual(channel._decode_hybi(frame)['payload'], body)
        with self.assertRaisesRegex(self.transport.Expired, 'message_limit'):
            channel._decode_hybi(struct.pack('!BBQ', 130, 255, 65537))

    def test_new_mask_starts_at_each_fragment(self):
        channel = self.transport.BoundedWebSocket()
        for kind, payload, mask in ((2, b'first', b'mask'), (128, b'second', b'\xff\x00\x00\xff')):
            frame = wire(payload, mask, kind)
            self.assertEqual(channel._decode_hybi(frame)['payload'], payload)
        self.assertFalse(channel.fragmenting)

    def test_empty_poll_still_honors_deadlines_and_buffered_data(self):
        for buffered in (False, True):
            with self.subTest(buffered=buffered), socket.socket() as source, socket.socket() as target:
                channel = self.transport.BoundedWebSocket()
                channel.socket = source
                channel.pending = lambda: buffered
                channel.recvmsg = lambda: None
                polls = 0

                def timeout(*args):
                    nonlocal polls
                    polls += 1
                    self.assertEqual(polls, 1)
                    return [], [], []

                with patch.object(self.transport.select, 'select', timeout):
                    result = self.transport.proxy(channel, target, lambda: polls and not buffered)
                self.assertEqual(result['reason'], 'peer_closed' if buffered else 'client_disconnect')

    def owner(self):
        from threading import Lock
        with patch.object(sys, 'path', [str(ROOT/'scripts'), str(ROOT/'remote'), *sys.path]):
            from input_owner import InputOwner
        owner = InputOwner.__new__(InputOwner)
        owner._state_lock = Lock()
        owner._lease = object()
        owner._retiring = owner._closing = False
        owner._socket = owner._failure = owner._owner = None
        owner.source_epoch = 'source'
        owner.delivery = 'host'
        owner._retire_reason = None
        owner._remote = dict(phase='active', enabled=True, source_epoch=owner.source_epoch,
                             terminal_count=0, owner_generation=1, lease_generation=1)
        return owner

    def test_drained_transport_sleeps_only_until_heartbeat(self):
        owner = self.owner()
        with owner.pump_events() as wake, socket.socket() as source, socket.socket() as target:
            self.assertIsNotNone(wake)
            channel = self.transport.BoundedWebSocket()
            channel.socket = source
            now = channel.last_pong = 10.
            waits, pings = [], []

            def poll(reads, writes, _, timeout):
                nonlocal now
                self.assertLess(len(waits), 3)
                waits.append(timeout)
                if writes:
                    return [], writes, []
                self.assertEqual(wake in reads, len(waits) == 2)
                now += timeout
                return [], [], []

            channel.ping = lambda data: pings.append(now)
            with patch.object(self.transport.time, 'monotonic', lambda: now), \
                    patch.object(self.transport.select, 'select', poll):
                self.transport.proxy(channel, target, lambda: bool(pings), idle_wake=wake)
            self.assertEqual(pings, [11.])
            self.assertEqual(waits[0], .05)
            self.assertAlmostEqual(waits[1], .95)

    def test_active_deadlines_and_unwatched_clients_keep_short_poll(self):
        owner = self.owner()
        for busy in ('legacy', 'recording', 'receipt', 'fragment', 'pong', 'startup', 'idle_policy'):
            with self.subTest(busy=busy), owner.pump_events() as wake, socket.socket() as source, \
                    socket.socket() as target:
                channel = self.transport.BoundedWebSocket()
                channel.socket = source
                now = self.transport.time.monotonic()
                channel.last_pong = None if busy == 'startup' else now
                if busy == 'receipt':
                    channel.last_receipt, channel.sent_bytes = now, 1
                if busy == 'fragment':
                    channel.message_started = now
                if busy == 'pong':
                    channel.expected_pong, channel.ping_started = b'pending', now
                waits = []

                def poll(reads, writes, _, timeout):
                    self.assertNotIn(wake, reads)
                    waits.append(timeout)
                    return [], [], []

                with patch.object(self.transport.select, 'select', poll):
                    self.transport.proxy(channel, target, lambda: len(waits) >= 2, receipts=True,
                                         microphone_active=lambda: busy == 'recording',
                                         activity=(lambda: True) if busy == 'idle_policy' else None,
                                         idle_wake=None if busy == 'legacy' else wake)
                self.assertEqual(waits, [.05, .05])

    def test_owner_changes_wake_before_any_concurrent_traffic(self):
        from select import select
        for event in ('retire', 'failure', 'close', 'blocked', 'stop', 'media', 'traffic'):
            owner = self.owner()
            lease = owner._lease
            with self.subTest(event=event), owner.pump_events() as wake, socket.socket() as source:
                channel = self.transport.BoundedWebSocket()
                channel.socket = source
                channel.last_pong = self.transport.time.monotonic()
                attempts = 0

                def poll(reads, writes, _, timeout):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        return [], [], []
                    if attempts == 3:
                        self.assertEqual(event, 'media')
                        self.assertEqual(timeout, .05)
                        self.assertFalse(select([wake], [], [], 0)[0])
                        return [], [], []
                    self.assertEqual(attempts, 2)
                    self.assertIn(wake, reads)
                    if event == 'retire':
                        owner.mark_retiring(lease, 'client_disconnect')
                    elif event == 'failure':
                        owner.fail('control_unavailable')
                    elif event == 'close':
                        owner.close()
                    elif event == 'blocked':
                        owner._store({'remote_input': dict(owner._remote, phase='blocked')})
                    elif event != 'traffic':
                        owner.wake_pump()
                    ready = select([wake], [], [], 0)[0]
                    self.assertEqual(bool(ready), event != 'traffic')
                    return ready + [target], [], []

                def cancelled():
                    return (not owner.pump_allowed(lease) or event == 'stop' and attempts == 2
                            or event == 'media' and attempts == 3)

                target, partner = socket.socketpair()
                with target, partner, patch.object(self.transport.select, 'select', poll):
                    partner.close()
                    result = self.transport.proxy(channel, target, cancelled, receipts=True, idle_wake=wake,
                                                  microphone_active=lambda: event == 'media' and attempts >= 2)
                expected = 'target_closed' if event == 'traffic' else 'client_disconnect'
                self.assertEqual(result['reason'], expected)
            self.assertIsNone(owner._pump_event)
            owner.wake_pump()

    def test_missing_or_busy_event_fd_falls_back_to_polling(self):
        import os
        owner = self.owner()
        with patch.object(os, 'eventfd', side_effect=OSError()), owner.pump_events() as unavailable:
            self.assertIsNone(unavailable)
        with owner.pump_events() as first, owner.pump_events() as other:
            self.assertIsNotNone(first)
            self.assertIsNone(other)
            owner.wake_pump()
            self.assertEqual(os.eventfd_read(first), 1)
        with self.assertRaises(OSError):
            os.fstat(first)
