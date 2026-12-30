from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import gzip
from http.client import HTTPResponse
import json
from pathlib import Path
import socket
import sys
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'


@unittest.skipUnless(RUNTIME.is_file(), 'requires the prepared remote runtime')
class RemoteHTTPTests(unittest.TestCase):
    def test_interrupted_static_response_restores_socket(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), *sys.path]):
            from gateway import Handler

        class Interrupted(Handler):
            def send_head(self):
                raise BrokenPipeError('interrupted static response')

        option = (socket.IPPROTO_TCP, socket.TCP_NODELAY)
        with socket.create_server(('127.0.0.1', 0)) as listener:
            with socket.create_connection(listener.getsockname(), 3) as client:
                peer, address = listener.accept()
                with peer:
                    peer.setsockopt(*option, 0)
                    client.sendall(b'GET /viewer.js HTTP/1.1\r\nHost: localhost\r\n\r\n')
                    with self.assertRaisesRegex(BrokenPipeError, 'interrupted static response'):
                        Interrupted(peer, address, SimpleNamespace(https_host=None))
                    self.assertEqual(peer.getsockopt(*option), 0)

    def test_static_response_restores_keepalive_socket(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), *sys.path]):
            from gateway import Handler

        asset = ROOT/'remote/wheel-input.js'
        option = (socket.IPPROTO_TCP, socket.TCP_NODELAY)
        for initial in (0, 1, None):
            with self.subTest(initial=initial), ExitStack() as stack:
                if initial is None:
                    client, peer = socket.socketpair()
                    stack.enter_context(client)
                else:
                    listener = stack.enter_context(socket.create_server(('127.0.0.1', 0)))
                    client = stack.enter_context(socket.create_connection(listener.getsockname(), 3))
                    peer, _ = listener.accept()
                    peer.setsockopt(*option, initial)
                stack.enter_context(peer)
                client.settimeout(3)
                seen = []

                class Observer(Handler):
                    def translate_path(self, path):
                        return str(asset)

                    def end_headers(self):
                        if initial is not None:
                            seen.append(self.connection.getsockopt(*option))
                        super().end_headers()

                server = SimpleNamespace(https_host=None, cookie_name='fixture', ime=False, password_login=None,
                                         state_lock=Lock(), connection=None)
                with ThreadPoolExecutor(1) as pool:
                    serving = pool.submit(Observer, peer, ('127.0.0.1', 1), server)
                    try:
                        for path in ('/wheel-input.js', '/session', '/wheel-input.js'):
                            client.sendall(f'GET {path} HTTP/1.1\r\nHost: localhost\r\nAccept-Encoding: gzip\r\n\r\n'.encode())
                            with HTTPResponse(client) as response:
                                response.begin()
                                self.assertFalse(response.will_close)
                                if path == '/session':
                                    self.assertEqual(response.status, 401)
                                    self.assertFalse(json.loads(response.read())['authenticated'])
                                else:
                                    self.assertEqual(response.status, 200)
                                    self.assertEqual(gzip.decompress(response.read()), asset.read_bytes())
                    finally:
                        client.close()
                        serving.result(timeout=4)
                if initial is not None:
                    self.assertEqual(seen, [1, initial, 1])
                    self.assertEqual(peer.getsockopt(*option), initial)


if __name__ == '__main__':
    unittest.main()
