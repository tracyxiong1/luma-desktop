"""Exercise /audio against in-memory control state and PCM pipes only."""
from contextlib import contextmanager
from functools import partial
import os
from pathlib import Path
import sys
from threading import Condition, Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
REMOTE_RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'


@unittest.skipUnless(REMOTE_RUNTIME.is_file(), 'requires the prepared remote runtime')
class SpeakerRetirementTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(ROOT/'scripts'), *sys.path]):
            from gateway import Connection, GatewayServer, Handler
            from remote_audio import FRAME_BYTES

        self.frame_bytes = FRAME_BYTES
        self.generation = Mock(return_value=6)
        self.captures = []
        self.sent = []
        self.closed = []
        owner = SimpleNamespace(transfer_generation=self.generation, pump_allowed=lambda _: True)
        self.server = SimpleNamespace(input_owner=owner, state_lock=Lock(), stopping=Event(),
                                      audio_condition=Condition(), audio_replacing=False, audio_stream=None,
                                      audio=SimpleNamespace(capture=self.source))
        self.server.begin_audio = partial(GatewayServer.begin_audio, self.server)
        self.server.finish_audio = partial(GatewayServer.finish_audio, self.server)
        self.server.connection = Connection('first', lease=object())
        self.peer, unused = os.pipe()
        self.addCleanup(os.close, self.peer)
        self.addCleanup(os.close, unused)
        self.handler = Mock(server=self.server)
        self.handler.connection.fileno.return_value = self.peer
        self.handler.lease_connection = partial(Handler.lease_connection, self.handler)
        self.handler.wfile.write.side_effect = self.send
        self.stream = partial(Handler.stream_audio, self.handler, profile='stereo', playback=None, replace=False)

    @contextmanager
    def source(self, profile):
        self.assertEqual(profile, 'stereo')
        stream = self.server.audio_stream
        self.assertIsNotNone(stream)
        self.captures.append(stream)
        read, write = os.pipe()
        try:
            self.assertEqual(os.write(write, self.pcm), len(self.pcm))
            yield read
        finally:
            os.close(read)
            os.close(write)
            self.assertIs(self.server.audio_stream, stream)
            self.closed.append(stream)

    def send(self, data):
        self.sent.append(bytes(data))
        self.server.connection.stop.set()

    def test_fresh_request_cannot_receive_a_retired_capture(self):
        from gateway import Connection

        self.pcm = bytes([0x3f])*self.frame_bytes
        self.stream('first')
        self.assertIsNone(self.server.audio_stream)
        self.assertEqual(self.captures, self.closed)
        self.server.connection = Connection('next', lease=object())
        self.stream('first')
        self.handler.json_response.assert_called_once_with(409, {'error': 'stale_connection'}, close=True)
        quiet = bytes(self.frame_bytes)
        self.pcm = quiet
        self.stream('next')
        self.assertEqual(self.sent, [bytes([0x3f])*self.frame_bytes, quiet])
        self.assertIsNot(self.captures[0], self.captures[1])
        self.assertEqual(self.captures, self.closed)

    def test_lock_between_read_and_write_rejects_the_complete_frame(self):
        self.generation.side_effect = [6, 6, 7]
        self.pcm = bytes([0x3f])*self.frame_bytes
        self.stream('first')
        self.assertFalse(self.sent)
        self.assertEqual(self.captures, self.closed)
        self.assertIsNone(self.server.audio_stream)
        self.handler.json_response.assert_called_once_with(409, {'error': 'stale_connection'}, close=True)

    def test_busy_and_cross_connection_replacement_never_release_the_running_recorder(self):
        from gateway import AudioStream, Connection, OwnerError

        previous = AudioStream(self.server.connection, 'stereo', 'playing')
        self.server.begin_audio(previous, False)
        self.stream('first')
        self.handler.json_response.assert_called_once_with(409, {'error': 'audio_busy'}, close=True)
        other = AudioStream(Connection('next', lease=object()), 'voice', 'playing')
        with self.assertRaises(OwnerError):
            self.server.begin_audio(other, True)
        self.assertIs(self.server.audio_stream, previous)
        self.assertFalse(previous.retire.is_set() or self.captures)
