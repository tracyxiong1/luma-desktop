from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from threading import Barrier, Event, Thread
import time
import unittest
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from network_fault import FaultProxy, viewer_url


class ViewerRelayTests(unittest.TestCase):
    def test_viewer_observation_is_opt_in_and_discards_private_fields(self):
        for enabled, path in ((False, '/websocket'), (True, '/other'), (True, '/websocket')):
            with self.subTest(enabled=enabled, path=path), closing(FaultProxy(1, observe_viewer=enabled)) as proxy:
                proxy.reject_websocket = True
                with closing(HTTPConnection('127.0.0.1', proxy.port, timeout=5)) as connection:
                    connection.request('GET', path + '?lease=fixture-a&interactive=1&receipt=1&images=2&token=fixture-b',
                                       headers={'Upgrade': 'websocket', 'Cookie': 'fixture-c'})
                    self.assertEqual(connection.getresponse().status, 503)
                record, = proxy.connections
                self.assertEqual(record['channel'], path)
                self.assertNotIn('fixture-', repr(record))
                if enabled and path == '/websocket':
                    self.assertEqual(record['viewer'], dict(interactive=True, receipt=True, images=2))
                else:
                    self.assertNotIn('viewer', record)

    def test_peer_backpressure_drains_large_frames_with_bounded_memory(self):
        body = bytes(range(256)) * (5 * 4096)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                rate = 64_000_000
                with closing(FaultProxy(server.server_port, bits_per_second=rate, backpressure=True)) as proxy:
                    start = time.monotonic()
                    with urlopen(proxy.url('/stream'), timeout=8) as response:
                        self.assertEqual(response.read(), body)
                    self.assertGreaterEqual(time.monotonic() - start, len(body) * 8 / rate - .01)
                    self.assertLessEqual(proxy.connections[0]['peak_queued_down'], (256 + 64) * 1024)
            finally:
                server.shutdown()
                thread.join(2)

    def test_proxy_preserves_mode_path_and_auth_fragment(self):
        with closing(FaultProxy(1)) as proxy:
            origin = f'http://127.0.0.1:{proxy.port}'
            self.assertEqual(proxy.url(''), origin + '/')
            for suffix in ('/#token=fixture', '/?lite=1&hd=1#token=fixture',
                           '/?lite=1&hd=0#token=fixture', '/page?a=%2f&a=2#key=a%2Bb'):
                self.assertEqual(proxy.url('http://127.0.0.1:1' + suffix), origin + suffix)

    def test_explicit_override_replaces_only_mode_fields(self):
        link = 'http://localhost:1/path?hd=0&lite=1&a=2&hd=0&a=3&b=#token=fixture'
        for mode, suffix in [('rfb', ''), ('hd', '&lite=1&hd=1'), ('low-bandwidth', '&lite=1&hd=0')]:
            self.assertEqual(viewer_url(link, mode),
                             'http://localhost:1/path?a=2&a=3&b=' + suffix + '#token=fixture')
        with self.assertRaises(ValueError):
            viewer_url(link, 'unknown')


class SharedRelayTests(unittest.TestCase):
    def test_shared_queue_trace_is_opt_in_bounded_and_only_labels_known_channels(self):
        with self.assertRaises(ValueError):
            FaultProxy(1, trace_shared=True)
        with closing(FaultProxy(1, shared_rate=True, bits_per_second=2000000)) as proxy:
            self.assertIsNone(proxy.queue_snapshot())
        with closing(FaultProxy(1, shared_rate=True, bits_per_second=2000000, trace_shared=True)) as proxy:
            events = proxy.shared_trace
            events.LIMIT = 2
            events.mark('wire_start')
            for i in range(2):
                events.reserve(i, 'down', 10, 11, 12, .075, 40)
                events.sent(i, 'down', 12.075, 12076000, 40)
            first = proxy.queue_snapshot()
            self.assertFalse(first['truncated'])
            self.assertEqual(first['reservations'][1][:-1], [1, 'down', 10000000, 11000000, 12000000, 75000, 40])
            self.assertEqual(first['writes'][1], [1, 'down', 12075000, 12076000, 40])
            events.mark('wire_end')
            events.reserve(2, 'down', 12, 12, 13, .075, 50)
            events.sent(2, 'down', 13.075, 13076000, 50)
            after = proxy.queue_snapshot()
            self.assertTrue(after['truncated'])
            self.assertEqual(len(after['writes']), 2)
            self.assertEqual(len(after['reservations']), 2)
            self.assertEqual(list(first['marks']), ['wire_start'])
            self.assertEqual(list(after['marks']), ['wire_start', 'wire_end'])
            states = [dict(channel=name, websocket=ws) for name, ws in (
                ('/microphone', True), ('/websocket', True), ('/websocket', False), ('/private-example', True))]
            self.assertEqual(events.snapshot(states)['channels'], ['/microphone', '/websocket', 'other', 'other'])

    def test_queue_trace_records_the_shaped_stream_without_its_contents(self):
        payload = b'unlogged-test-content' * 250

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                with closing(FaultProxy(server.server_port, shared_rate=True, bits_per_second=2000000,
                                        trace_shared=True)) as proxy:
                    with urlopen(f'http://127.0.0.1:{proxy.port}/unlogged-example', timeout=5) as response:
                        self.assertEqual(response.read(), payload)
                trace = proxy.queue_snapshot()
            finally:
                server.shutdown()
                worker.join()
        self.assertNotIn('unlogged', repr(trace))
        self.assertEqual(trace['channels'], ['other'])
        self.assertFalse(trace['truncated'])
        for direction in ('up', 'down'):
            queued = [r[6] for r in trace['reservations'] if r[1] == direction]
            sent = [r[4] for r in trace['writes'] if r[1] == direction]
            self.assertTrue(queued)
            self.assertEqual(sum(queued), sum(sent))
            self.assertLessEqual(max(sent), 4096)

    def test_stream_bytes_on_a_reused_http_connection(self):
        control_body = b'C' * 4096
        audio_body = b'A' * 256

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                audio = self.path == '/audio'
                body = audio_body if audio else control_body
                self.send_response(200)
                if audio:
                    self.send_header('Connection', 'close')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            proxy = FaultProxy(server.server_port, bits_per_second=8_000_000, shared_rate=True,
                               watch_stream='/audio')
            try:
                connection = HTTPConnection('127.0.0.1', proxy.port, timeout=5)
                try:
                    connection.request('POST', '/disconnect', body=b'POST /audio HTTP/1.1\r\n\r\n')
                    self.assertEqual(connection.getresponse().read(), control_body)
                    self.assertNotIn('stream_path', proxy.connections[0])
                    connection.request('POST', '/audio', body=b'{}')
                    self.assertEqual(connection.getresponse().read(), audio_body)
                finally:
                    connection.close()
            finally:
                try:
                    proxy.close()
                finally:
                    server.shutdown()
                    worker.join()

        self.assertEqual(len(proxy.connections), 1)
        record = proxy.connections[0]
        self.assertEqual(record['channel'], '/disconnect')
        self.assertEqual(record['stream_path'], '/audio')
        self.assertGreaterEqual(record['stream_sent_down'], len(audio_body))
        self.assertGreaterEqual(record['sent_down'] - record['stream_sent_down'], len(control_body))

    def test_rate_change_affects_an_open_download(self):
        send_body = Event()
        size = 64 * 1024

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(size))
                self.end_headers()
                if send_body.wait(5):
                    self.wfile.write(b'A' * size)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                proxy = FaultProxy(server.server_port, bits_per_second=8_000_000, shared_rate=True)
                try:
                    with urlopen(f'http://127.0.0.1:{proxy.port}/stream', timeout=8) as response:
                        rate = 512_000
                        queued = proxy.shared_clock.copy()
                        before = time.monotonic_ns() // 1000
                        changed = proxy.set_shared_rate(rate, delay=.03)
                        self.assertLessEqual(before, changed)
                        self.assertLessEqual(changed, time.monotonic_ns() // 1000)
                        self.assertEqual(queued, proxy.shared_clock)
                        self.assertEqual(proxy.connections[0]['delay'], .03)
                        with self.assertRaises(ValueError):
                            proxy.set_shared_rate(rate * 2, delay=-1)
                        self.assertEqual(proxy.bits_per_second, rate)
                        started = time.monotonic()
                        send_body.set()
                        self.assertEqual(response.read(), b'A' * size)
                        self.assertGreaterEqual(time.monotonic() - started, size * 8 / rate * .98)
                    self.assertEqual(len(proxy.connections), 1)
                finally:
                    proxy.close()
            finally:
                server.shutdown()
                worker.join()

    def test_two_downloads_obey_one_serialization_budget(self):
        rate = 512_000
        size = 64 * 1024

        def transfer(shared):
            started = []
            barrier = Barrier(2, action=lambda: started.append(time.monotonic()), timeout=5)

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    body = self.path[-1:].encode() * size
                    barrier.wait()
                    self.send_response(200)
                    self.send_header('Content-Length', str(size))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_):
                    pass

            with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
                worker = Thread(target=server.serve_forever)
                worker.start()
                try:
                    proxy = FaultProxy(server.server_port, bits_per_second=rate, shared_rate=shared)
                    try:
                        def download(letter):
                            with urlopen(f'http://127.0.0.1:{proxy.port}/{letter}', timeout=8) as response:
                                self.assertEqual(response.read(), letter.encode() * size)
                            return time.monotonic()

                        with ThreadPoolExecutor(2) as pool:
                            ends = list(pool.map(download, ('A', 'B')))
                        return max(ends) - started[0]
                    finally:
                        proxy.close()
                finally:
                    server.shutdown()
                    worker.join()

        independent = transfer(False)
        shared = transfer(True)
        self.assertGreaterEqual(shared, (2 * size * 8 / rate) * .98)
        self.assertGreaterEqual(shared, independent * 1.5)
