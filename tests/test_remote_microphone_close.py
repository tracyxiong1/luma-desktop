from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import struct
import sys
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
REMOTE_RUNTIME = ROOT / '.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'
sys.path.insert(0, str(ROOT / 'remote'))


@unittest.skipUnless(REMOTE_RUNTIME.is_file(), 'requires the prepared remote runtime')
class MicrophoneCloseTests(unittest.TestCase):
    def check_locked_close(self, acknowledge):
        from gateway import Handler, MICROPHONE_FRAME_BYTES, OwnerError
        from transport import BoundedWebSocket

        generation = Mock(side_effect=[1, OwnerError('audio_locked', 409)])
        events = []
        played = []

        @contextmanager
        def microphone():
            read, write = os.pipe()
            with os.fdopen(read, 'rb') as output:
                try:
                    with os.fdopen(write, 'wb') as stdin:
                        yield SimpleNamespace(stdin=stdin, poll=lambda: None)
                finally:
                    played.append(output.read())

        server = SimpleNamespace(input_owner=SimpleNamespace(transfer_generation=generation, pump_allowed=lambda _: True),
                                 microphone=SimpleNamespace(microphone=microphone), stopping=Event(),
                                 record_event=lambda name, **details: events.append((name, details)))
        connection = SimpleNamespace(lease='fixture', stop=Event())
        reason = struct.pack('>H', 4001) + b'microphone_locked'
        with socket.create_server(('127.0.0.1', 0)) as listener:
            with socket.create_connection(listener.getsockname(), timeout=2) as peer:
                socket_to_peer, _ = listener.accept()
                with socket_to_peer, ThreadPoolExecutor(max_workers=1) as worker:
                    websocket = BoundedWebSocket()
                    websocket.socket, websocket.client = socket_to_peer, False
                    frame = websocket._encode_hybi(2, bytes(MICROPHONE_FRAME_BYTES), os.urandom(4))
                    peer.sendall(frame + frame)
                    handler = SimpleNamespace(request=websocket, server=server)
                    task = worker.submit(Handler.receive_microphone, handler, connection)
                    expected = websocket._encode_hybi(2, b'\x01') + websocket._encode_hybi(8, reason)
                    with peer.makefile('rb') as incoming:
                        self.assertEqual(incoming.read(len(expected)), expected)
                        if acknowledge:
                            peer.sendall(websocket._encode_hybi(8, reason, os.urandom(4)))
                        self.assertEqual(incoming.read(1), b'')
                    task.result(timeout=1)

        self.assertEqual(played, [b''])
        self.assertEqual(events, [('microphone_stopped', dict(reason='microphone_locked', frames=0, dropped=0))])

    def test_delivers_lock_close_with_queued_audio(self):
        self.check_locked_close(acknowledge=True)

    def test_closes_after_bounded_wait_for_peer(self):
        self.check_locked_close(acknowledge=False)
