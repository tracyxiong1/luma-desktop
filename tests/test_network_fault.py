from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from threading import Barrier, Event, Thread
import time
import unittest
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from network_fault import FaultProxy


class SharedRelayTests(unittest.TestCase):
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
                        proxy.set_shared_rate(rate)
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
