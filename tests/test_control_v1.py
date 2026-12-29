"""Shared v1 examples for the compositor, Settings, sessionctl and input gateway."""
from contextlib import nullcontext
from io import BytesIO
import json
import os
from pathlib import Path
import re
import runpy
import signal
import sys
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = json.loads((ROOT/'tests/fixtures/control-v1.json').read_text())
with patch.object(sys, 'path', [str(ROOT/name) for name in ('scripts', 'remote', 'settings')] + sys.path):
    from control_client import ControlClient, SnapshotPoller
    from control_frames import ControlFrames, FRAME_BYTES
    from control_status import RuntimeStatus
    from input_owner import InputOwner, Lease
    from rfb_capture import KeyEvent, PointerEvent, ScrollEvent


class ControlContractTests(unittest.TestCase):
    def test_inventory_includes_multiline_patterns_and_guarded_commands(self):
        source = (ROOT/'crates/luma-compositor/src/control.rs').read_text()
        # Match only the outer dispatch arms. The display branch matches a
        # second time on a subset, and many other strings are field names.
        dispatch = source.split('match command {', 1)[1].split('"unsupported_command"', 1)[0]
        indent = re.match(r'\n( +)', dispatch)[1]
        patterns = re.findall(r'^' + indent + r'((?:\| )?"\w+"(?: \| "\w+")*)', dispatch, re.M)
        names = re.findall(r'"(\w+)"', ' '.join(patterns))
        previous = [name for group in SAMPLES['v5_commands'].values() for name in group]
        self.assertEqual(len(set(previous)), 87)
        self.assertCountEqual(['hello', *names], previous + SAMPLES['added_commands'])
        self.assertFalse(set(names).intersection(SAMPLES['retired']))

    def test_synchronous_client_reads_the_shared_snapshot_before_the_reply(self):
        with patch('control_client.socket.socket') as connect, patch.object(
                Path, 'read_text', return_value=SAMPLES['hello']['token']):
            connection = connect.return_value
            connection.recv.side_effect = [(json.dumps(SAMPLES[key]) + '\n').encode()
                                           for key in ('hello_reply', 'snapshot', 'subscribe_reply', 'status_reply')]
            with ControlClient('unused') as core:
                self.assertEqual(core.request('subscribe'), SAMPLES['subscribe_reply'])
                self.assertEqual(core.snapshot, SAMPLES['snapshot'])
                self.assertEqual(RuntimeStatus.read(core), RuntimeStatus(True, True))
            self.assertEqual([json.loads(item.args[0]) for item in connection.sendall.call_args_list],
                             [SAMPLES[key] for key in ('hello', 'subscribe', 'status')])

    def test_conditional_poll_reuses_only_a_confirmed_snapshot(self):
        first = SAMPLES['snapshot']
        reply = SAMPLES['subscribe_reply']
        updated = dict(first, revision=5, state={'windows': []})
        frames = [SAMPLES['hello_reply'], first, reply, SAMPLES['unchanged_reply'],
                  first, dict(reply, id=4), updated, dict(reply, id=5, revision=5)]
        with patch('control_client.socket.socket') as connect, patch.object(
                Path, 'read_text', return_value=SAMPLES['hello']['token']):
            connection = connect.return_value
            connection.recv.side_effect = [(json.dumps(item) + '\n').encode() for item in frames]
            with SnapshotPoller('unused') as core:
                snapshot = core.state()
                self.assertEqual(snapshot, first)
                self.assertIs(core.state(), snapshot)
                # A legacy compositor ignores the hint and sends a full snapshot.
                self.assertIsNot(core.state(), snapshot)
                self.assertEqual(core.state(), updated)
            requests = [json.loads(item.args[0]) for item in connection.sendall.call_args_list]
            self.assertEqual(requests[0], SAMPLES['poll_hello'])
            self.assertNotIn('if_revision', requests[1])
            self.assertEqual(requests[2], SAMPLES['conditional'])
            self.assertEqual([item['if_revision'] for item in requests[2:]], [4, 4, 4])

    def test_polling_never_silently_accepts_a_missing_or_stale_frame(self):
        first = SAMPLES['snapshot']
        reply = dict(SAMPLES['subscribe_reply'], id=3)
        ok = dict(reply, unchanged=True)
        for extra, last in [
                ([], reply), ([], dict(ok, status='rejected')), ([], dict(ok, epoch='core-2')),
                ([], dict(ok, revision=5)), ([], dict(ok, unchanged=1)), ([first], ok),
                ([dict(first, version=True)], reply), ([dict(first, version=2)], reply),
                ([first], dict(reply, unchanged=False)), ([first], dict(reply, unchanged=1)),
                ([dict(first, state=None)], reply), ([dict(first, revision=3)], dict(reply, revision=3)),
                ([dict(first, revision=2**64)], dict(reply, revision=2**64)),
                ([first], dict(reply, revision=5)), ([dict(first, epoch='core-2')], reply)]:
            frames = [SAMPLES['hello_reply'], first, SAMPLES['subscribe_reply'], *extra, last]
            with self.subTest(last=last), patch('control_client.socket.socket') as connect, patch.object(
                    Path, 'read_text', return_value=SAMPLES['hello']['token']):
                connect.return_value.recv.side_effect = [(json.dumps(item) + '\n').encode() for item in frames]
                with SnapshotPoller('unused') as core:
                    self.assertEqual(core.state(), first)
                    with self.assertRaises(RuntimeError):
                        core.state()
                    self.assertIsNone(core.snapshot)

    def test_first_snapshot_cannot_be_skipped(self):
        with patch('control_client.socket.socket') as connect, patch.object(
                Path, 'read_text', return_value=SAMPLES['hello']['token']):
            frames = [SAMPLES['hello_reply'], dict(SAMPLES['unchanged_reply'], id=2)]
            connect.return_value.recv.side_effect = [(json.dumps(item) + '\n').encode() for item in frames]
            with SnapshotPoller('unused') as core:
                with self.assertRaises(RuntimeError):
                    core.state()

    def test_streamed_snapshot_is_published_only_when_complete(self):
        snapshot = dict(SAMPLES['snapshot'], state=dict(SAMPLES['snapshot']['state'],
                                                        windows=[{'title': 'x' * FRAME_BYTES}]))
        header = (json.dumps(SAMPLES['stream_header']) + '\n').encode()
        body = (json.dumps(snapshot, separators=(',', ':')) + '\n').encode()
        self.assertEqual(len(body), SAMPLES['stream_header']['bytes'])
        frames = ControlFrames()
        self.assertIsNone(frames.read(BytesIO(header + body[:-1]).read))
        tail = BytesIO(body[-1:] + (json.dumps(SAMPLES['subscribe_reply']) + '\n').encode())
        self.assertEqual(frames.read(tail.read), snapshot)
        self.assertEqual(frames.read(tail.read), SAMPLES['subscribe_reply'])

    def test_settings_ready_with_no_diagnostics_in_either_message_order(self):
        with patch.object(sys, 'path', [str(ROOT/'settings')] + sys.path):
            displays = runpy.run_path(str(ROOT/'settings/main.py'))['Displays']
        for status_first in (True, False):
            for remote in (True, False):
                panel = Mock(epoch=None, requests={1: 'hello'}, snapshot_received=False, ready=False,
                             remote=None, output={}, virtual_scale_output={}, confirmation=None, dirty=False,
                             pending=None, change_error='')
                displays.process(panel, SAMPLES['hello_reply'])
                self.assertEqual(panel.send.call_args_list, [call('subscribe'), call('runtime_status')])
                panel.requests.update({2: 'subscribe', 3: 'runtime_status'})
                messages = [SAMPLES['snapshot'], dict(SAMPLES['status_reply'], remote_input={'enabled': remote})]
                if status_first:
                    messages.reverse()
                displays.process(panel, messages[0])
                self.assertFalse(panel.ready)
                displays.process(panel, messages[1])
                displays.process(panel, SAMPLES['subscribe_reply'])
                self.assertTrue(panel.ready)
                self.assertIs(panel.remote, remote)
                panel.socket.abort.assert_not_called()

    def test_locker_retry_checks_live_status_before_signalling_the_owner(self):
        # Synthetic owner and pidfd. The test never sends a real signal.
        session = dict(session_status='running', session_pid=os.getpid(), session_start_ticks='7',
                       runtime='unused', locker_retry_supported=True)
        stat = '1 (owner) ' + '0 ' * 19 + '7'
        with (patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]),
              patch.object(sys, 'argv', ['sessionctl.py', 'unused', 'restart-locker']),
              patch.object(sys, 'dont_write_bytecode', True),
              patch.object(Path, 'read_text', side_effect=[json.dumps(session), stat, stat]),
              patch.object(Path, 'read_bytes', return_value=b'scripts/run-session.py\0'),
              patch('control_client.ControlClient') as client,
              patch('os.pidfd_open', return_value=42), patch('os.close'),
              patch('signal.pidfd_send_signal') as send):
            core = client.return_value.__enter__.return_value
            core.epoch = 'core-1'
            core.request.return_value = SAMPLES['status_reply']
            runpy.run_path(str(ROOT/'scripts/sessionctl.py'))
            core.request.assert_called_once_with('runtime_status')
            send.assert_called_once_with(42, signal.SIGRTMIN + 3)

    def test_only_older_cores_allow_a_metrics_fallback(self):
        core = Mock(epoch='core-1')
        unsupported = dict(event='reply', status='rejected', reason='unsupported_command', epoch=core.epoch)
        core.request.side_effect = [unsupported, dict(SAMPLES['status_reply'], locker_retry_available=False)]
        self.assertEqual(RuntimeStatus.read(core), RuntimeStatus(True, False))
        self.assertEqual(core.request.call_args_list, [call('runtime_status'), call('metrics')])
        legacy = dict(event='reply', status='accepted', epoch=core.epoch, remote_input={'enabled': True})
        self.assertEqual(RuntimeStatus.decode(legacy, core.epoch, 'metrics'), RuntimeStatus(True, False))
        for reply in (dict(unsupported, epoch='old'), dict(unsupported, reason='stale_epoch'),
                      legacy,
                      dict(SAMPLES['status_reply'], locker_retry_available=1),
                      dict(SAMPLES['status_reply'], remote_input={'enabled': 'false'})):
            core.request.reset_mock()
            core.request.side_effect = [reply]
            with self.assertRaises(ValueError):
                RuntimeStatus.read(core)
            core.request.assert_called_once_with('runtime_status')

    def test_gateway_preserves_lease_and_input_event_order(self):
        sample = SAMPLES['seat_input']
        owner = Mock()
        owner._serial.return_value = nullcontext(100)
        owner._rpc.return_value = {'status': 'accepted'}
        lease = Lease('a' * 32, 7, 'test', 11, 0, 1)
        events = [KeyEvent(97, True), PointerEvent(1, 420, 60),
                  ScrollEvent(420, 60, -32, 160), KeyEvent(97, False)]
        InputOwner.seat_input(owner, lease, events)
        owner._active.assert_called_once_with(lease)
        owner._rpc.assert_called_once_with(sample['command'], 100, **{
            key: value for key, value in sample.items() if key not in ('command', 'id', 'epoch')})
