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

    def test_pixel_references_require_explicit_v3_negotiation(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from gateway import pixel_cache_mode
        self.assertEqual(pixel_cache_mode('images=3&pixel=1'), 1)
        self.assertEqual(pixel_cache_mode('images=3&pixel=2'), 2)
        for query in ('', 'pixel=2', 'images=3', 'images=2&pixel=2', 'images=3&pixel=3',
                      'images=3&pixel=2&pixel=', 'images=3&pixel=1&pixel=2', 'images=3&pixel=2&images='):
            with self.subTest(query=query):
                self.assertEqual(pixel_cache_mode(query), 0)

    def test_binary_probe_requires_explicit_v3_negotiation(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from gateway import wants_binary_probe_reply
        options = ['images=3', 'interactive=1', 'receipt=1', 'echo=1']
        self.assertTrue(wants_binary_probe_reply('&'.join(options)))
        for i, item in enumerate(options):
            key = item.split('=')[0]
            for replacement in ('', key + '=', key + '=2', item + '&' + item, item + '&' + key + '='):
                query = '&'.join(options[:i] + [replacement] + options[i+1:])
                with self.subTest(query=query):
                    self.assertFalse(wants_binary_probe_reply(query))
        with patch.dict(self.transport.BROWSER_LIMITS, binary_probe_reply=False):
            self.assertFalse(wants_binary_probe_reply('&'.join(options)))

    def test_partial_binary_reply_retains_the_text_retry_key(self):
        channel = self.transport.BoundedWebSocket()
        channel.client = False
        channel.binary_probe_reply = True
        output = bytearray()

        def short_write(data):
            output.extend(data[:7])
            return len(data[:7])

        probe = b'h:AAECAwQFBgcICQoLDA0ODw'
        with patch.object(channel, 'socket') as endpoint:
            endpoint.send.side_effect = short_write
            for _ in range(2):
                with self.assertRaises(self.transport.WebSocketWantWriteError):
                    channel.send_health(probe)
                self.assertEqual(channel._previous_sendmsg, probe)
            channel.send_health(probe)
        self.assertIsNone(channel._previous_sendmsg)
        self.assertEqual(output, b'\x82\x11\x42' + bytes(range(16)))

    def test_idle_pixel_and_health_echo_downlink_budget(self):
        # Count WebSocket headers and payloads for one complete origin pixel and
        # one health echo. The independent gateway Ping runs on its own clock.
        limits = self.transport.BROWSER_LIMITS
        self.assertGreater(limits['receipt_window_bytes'], 0)
        self.assertIs(type(limits['image_cache']), int)
        self.assertIn(limits['image_cache'], (1, 2))
        self.assertTrue(limits['image_cache_zlib'])
        self.assertIs(limits['base64_probes'], True)
        pixel = struct.pack('!BBH4Hi4s', 0, 0, 1, 0, 0, 1, 1, 0, b'\x12\x34\x56\x00')
        nonce = b'AAECAwQFBgcICQoLDA0ODw'
        legacy = b'luma-health:' + nonce
        data = self.idle_exchange(pixel, legacy)
        self.assertEqual(len(data), 23 + 36)
        self.assertEqual(data, b'\x82\x15\x00' + pixel + b'\x81\x22' + legacy)

        probe = b'h:' + nonce if limits.get('short_probe_prefix') is True else legacy
        options = {'image_cache_pixel': True} if limits.get('image_cache_pixel') is True else {}
        data = self.idle_exchange(pixel, probe, **options)
        self.assertEqual(len(data), 8 + 26)
        self.assertEqual(data, b'\x82\x06\x40' + pixel[15:] + b'\x81\x18' + probe)

        self.assertIs(limits['image_cache_pixel_repeat'], True)
        both = self.idle_exchange(pixel, probe, image_cache_pixel=2, copies=2)
        self.assertEqual(both, data + b'\x82\x01\x41' + b'\x81\x18' + probe)
        self.assertEqual(len(both) - len(data), 3 + 26)

        self.assertIs(limits['binary_probe_reply'], True)
        binary = self.idle_exchange(pixel, probe, image_cache_pixel=2, binary_probe_reply=True, copies=2)
        reply = b'\x82\x11\x42' + bytes(range(16))
        self.assertEqual(binary, b'\x82\x06\x40' + pixel[15:] + reply + b'\x82\x01\x41' + reply)
        self.assertEqual(len(binary), 8 + 19 + 3 + 19)

    def idle_exchange(self, pixel, probe, copies=1, **options):
        browser, source = socket.socketpair()
        target, exporter = socket.socketpair()
        with browser, source, target, exporter, patch.object(self.transport, 'time', wraps=self.transport.time) as clock:
            clock.monotonic.return_value = 10.
            channel = self.transport.BoundedWebSocket()
            channel.socket, channel.client = source, False
            exporter.sendall(pixel)
            sent = 1
            replies = 0
            polls = 0

            def exchange_complete():
                nonlocal sent, replies, polls
                polls += 1
                self.assertLess(polls, 32, 'idle exchange stalled')
                if channel.health_reply_count == copies:
                    return True
                if channel.health_reply_count == sent:
                    exporter.sendall(pixel)
                    sent += 1
                if channel.sent_bytes == len(pixel) * (replies + 1):
                    # Receipts count bytes in the reconstructed RFB stream.
                    receipt = f'luma-received:{channel.sent_bytes:016x}'.encode()
                    browser.sendall(wire(receipt, b'mask', 0x81) + wire(probe, b'echo', 0x81))
                    replies += 1
                return False

            result = self.transport.proxy(channel, target, exchange_complete, receipts=True, interactive=True,
                                          image_cache=3, **options)
            self.assertEqual(result['reason'], 'client_disconnect')
            self.assertEqual(result['browser_receipt_count'], copies)
            self.assertEqual(result['browser_probe_count'], copies)
            self.assertEqual(channel.sent_bytes, len(pixel) * copies)
            self.assertEqual(channel.received_bytes, len(pixel) * copies)
            source.shutdown(socket.SHUT_WR)
            with browser.makefile('rb') as stream:
                return stream.read()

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
