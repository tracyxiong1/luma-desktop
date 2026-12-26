"""Offline microphone timing checks using an undrained, one-frame pipe."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
REMOTE_RUNTIME = ROOT / '.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'
sys.path[:0] = [str(ROOT / 'remote'), str(REMOTE_RUNTIME.parents[1])]


@contextmanager
def player():
    reader, writer = os.pipe()
    with os.fdopen(reader, 'rb'), os.fdopen(writer, 'wb') as stdin:
        yield SimpleNamespace(stdin=stdin, poll=lambda: None)


@unittest.skipUnless(REMOTE_RUNTIME.is_file(), 'requires the prepared remote runtime')
class MicrophoneDeliveryTests(unittest.TestCase):
    def receive(self, mode='segments', *, revoked=False, ack_failure=False):
        from gateway import Connection, Handler, MICROPHONE_FRAME_BYTES

        owner = Mock()
        owner.transfer_generation.side_effect = [1, 2 if revoked else 1, 1]
        ws = Mock(socket=None, health_replies=[])
        ws.recvmsg.side_effect = [bytes(MICROPHONE_FRAME_BYTES)] * 2 + [None]
        if ack_failure:
            ws.sendmsg.side_effect = [None, OSError()]
        server = SimpleNamespace(input_owner=owner, stopping=Event(), record_event=Mock(),
                                 microphone=SimpleNamespace(microphone=player))
        handler = SimpleNamespace(request=ws, server=server, microphone_delivery=None)
        connection = Connection('synthetic', lease='synthetic')
        with patch.dict(os.environ, {'LUMA_TRACE_DELIVERY': mode}):
            Handler.receive_microphone(handler, connection)
        self.assertFalse(connection.microphone_active.is_set())
        self.assertEqual(ws.sendmsg.call_count, 1 if revoked else (2 if ack_failure else 3))
        self.assertEqual(owner.transfer_generation.call_count, 2 if revoked or ack_failure else 3)
        server.record_event.assert_called_once_with(
            'microphone_stopped', reason=('microphone_locked' if revoked else
                                          'microphone_unavailable' if ack_failure else 'microphone_closed'),
            frames=0 if revoked else (1 if ack_failure else 2), dropped=int(not revoked and not ack_failure))
        return handler.microphone_delivery

    def test_opt_in_and_pipe_pressure(self):
        for mode in ('', '1'):
            self.assertIsNone(self.receive(mode))
        trace = self.receive()
        self.assertEqual(set(trace), {'started_us', 'finished_us', 'frames', 'dropped',
                                      'reason', 'truncated', 'fields', 'rows'})
        self.assertEqual(trace['fields'], ['received_us', 'authorized_us', 'pipe_us', 'dropped', 'ack_us'])
        self.assertEqual((trace['frames'], trace['dropped'], trace['truncated']), (2, 1, False))
        self.assertEqual([row[3] for row in trace['rows']], [False, True])
        times = [trace['started_us']]
        for received, authorized, pipe, _, ack in trace['rows']:
            times.extend((received, authorized, pipe, ack))
        times.append(trace['finished_us'])
        self.assertEqual(times, sorted(times))

    def test_revocation_and_incomplete_ack(self):
        self.assertEqual(self.receive(revoked=True)['rows'], [])
        self.assertIsNone(self.receive(ack_failure=True)['rows'][0][-1])

    def test_truncation_keeps_totals(self):
        with patch('gateway.MICROPHONE_TRACE_LIMIT', 1):
            trace = self.receive()
        self.assertEqual((len(trace['rows']), trace['frames'], trace['dropped'], trace['truncated']),
                         (1, 2, 1, True))

    def test_private_recordings_do_not_replace_or_leak_partial_results(self):
        from gateway import save_microphone_delivery

        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            for trace in (self.receive(), self.receive(revoked=True)):
                save_microphone_delivery(run, trace)
            files = list(run.glob('remote-microphone-delivery-*.json'))
            self.assertEqual(sorted(json.loads(path.read_text())['frames'] for path in files), [0, 2])
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in files))
            save_microphone_delivery(run / 'missing', trace)
            save_microphone_delivery(run, object())
            with patch('gateway.os.link', side_effect=FileExistsError):
                save_microphone_delivery(run, trace)
            self.assertCountEqual(run.iterdir(), files)


if __name__ == '__main__':
    unittest.main()
