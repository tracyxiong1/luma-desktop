"""Exercise clipboard transfer boundaries without opening a desktop or a socket."""
from dataclasses import replace
from functools import partial
from io import BytesIO
from pathlib import Path
import sys
from threading import BoundedSemaphore, Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'
LIMIT = 256 * 1024


class ClipboardLeaseTests(unittest.TestCase):
    def test_lock_generation_checked_before_passing_a_descriptor(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(ROOT/'scripts'), *sys.path]):
            from input_owner import InputOwner, OwnerError

        owner = InputOwner.__new__(InputOwner)
        owner._request_lock = Lock()
        owner._clipboard_sequence = 0
        owner._active = Mock()
        owner._clipboard_generation = Mock(return_value=4)
        owner._clipboard_rpc = Mock()
        with patch('input_owner.socket.socket') as channel:
            for sequence, (operation, text) in enumerate((('send', '汉' * 1025), ('receive', None)), 1):
                with self.subTest(operation=operation), self.assertRaisesRegex(OwnerError, 'clipboard_locked'):
                    owner.clipboard(object(), sequence, operation, text, generation=3, buffered=True)
            channel.assert_not_called()
        owner._clipboard_rpc.assert_not_called()


@unittest.skipUnless(RUNTIME.is_file(), 'requires the prepared remote runtime')
class ClipboardHTTPTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), *sys.path]):
            from gateway import Connection, Handler
            from transfer_permissions import TransferPermissions

        self.owner = Mock()
        self.owner.unlocked_generation.return_value = 3
        self.owner.clipboard_generation.return_value = 3
        self.owner.pump_allowed.return_value = True
        self.owner.clipboard.return_value = {}
        self.connection = Connection('first', lease=object())
        server = SimpleNamespace(input_owner=self.owner, connection=self.connection, state_lock=Lock(),
                                 stopping=Event(), clipboard_image=True, clipboard_text_slots=BoundedSemaphore(2))
        server.clipboard_image_lock = Lock()
        server.activity = Mock(return_value=True)
        server.transfers = TransferPermissions(False, False, True, True)
        self.handler = Mock(server=server)
        self.handler.lease_connection = partial(Handler.lease_connection, self.handler)
        self.transfer = partial(Handler.transfer_clipboard, self.handler, image=False)
        self.clock = 0

    def request(self, body, during_read=None, image=None):
        source = BytesIO(body)

        def read(size):
            chunk = source.read(min(size, 4096))
            if during_read:
                self.clock += .1
                during_read()
            return chunk

        self.handler.headers = {'Content-Length': str(len(body))}
        if image:
            self.handler.headers.update({'X-Luma-Clipboard-Operation':image, 'X-Luma-Clipboard-Sequence':'1',
                                         'Content-Type':'image/png', 'X-Luma-Lease':'first'})
        self.handler.rfile.read1.side_effect = read
        with patch('gateway.time', monotonic=lambda: self.clock):
            self.transfer(image=bool(image))

    def test_disabled_direction_cannot_use_an_active_lease(self):
        server = self.handler.server
        server.transfers = replace(server.transfers, send=False)
        self.request(b'{"lease":"first","sequence":1,"operation":"send","text":"' + b'a'*LIMIT + b'"}')
        self.handler.json_response.assert_called_once_with(403, {'error':'clipboard_disabled'}, close=True)
        self.owner.clipboard.assert_not_called()
        self.owner.clipboard_generation.assert_not_called()
        server.activity.assert_not_called()

    def test_lock_and_unlock_during_partial_upload(self):
        def lock_cycle():
            self.owner.unlocked_generation.return_value = 4

        self.request(b'{"lease":"first","sequence":1,"operation":"send","text":"' + b'a'*LIMIT + b'"}', lock_cycle)
        self.handler.json_response.assert_called_once_with(409, {'error':'clipboard_locked'}, close=True)
        self.handler.rfile.read1.assert_called_once()
        self.owner.clipboard.assert_not_called()

    def test_worst_case_json_expansion_fits(self):
        self.request(b'{"lease":"first","sequence":1,"operation":"send","text":"' + b'\\u0061'*LIMIT + b'"}')
        self.handler.json_response.assert_called_once_with(200, {}, close=True)
        self.handler.server.activity.assert_called_once_with(self.connection)
        self.owner.clipboard.assert_called_once_with(self.connection.lease, 1, 'send', 'a'*LIMIT, None, False,
                                                     generation=3, buffered=True)

    def test_png_activity_once_per_successful_operation(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), *sys.path]):
            from clipboard_buffer import store_payload

        def transfer(lease, sequence, operation, generation, fd):
            if operation == 'receive':
                store_payload(fd, bytes(45))
            return {'size':45}

        self.owner.clipboard_image.side_effect = transfer
        with patch('gateway.check_png', return_value=True):
            self.request(bytes(45), image='send')
            self.handler.json_response.assert_called_once_with(200, {}, close=True)
            self.handler.server.activity.assert_called_once_with(self.connection)
            self.handler.server.activity.reset_mock()
            self.request(b'', image='receive')
            self.handler.send_response.assert_called_once_with(200)
            self.handler.server.activity.assert_called_once_with(self.connection)
        self.assertEqual(self.owner.clipboard_image.call_count, 2)

    def test_expired_upload_cannot_publish_or_renew(self):
        self.connection.idle = Mock()
        self.connection.idle.expired.return_value = False

        def expire():
            self.connection.idle.expired.return_value = True

        self.request(b'{"lease":"first","sequence":1,"operation":"send","text":"' + b'a'*LIMIT + b'"}', expire)
        self.handler.json_response.assert_called_once_with(409, {'error':'idle_timeout'}, close=True)
        self.handler.server.activity.assert_not_called()
        self.owner.clipboard.assert_not_called()

    def test_expiry_before_png_publication(self):
        self.connection.idle = Mock()
        self.connection.idle.expired.return_value = False

        def validate(data):
            self.connection.idle.expired.return_value = True
            return True

        with patch('gateway.check_png', side_effect=validate):
            self.request(bytes(45), image='send')
        self.handler.json_response.assert_called_once_with(409, {'error':'idle_timeout'}, close=True)
        self.handler.server.activity.assert_not_called()
        self.owner.clipboard_image.assert_not_called()

    def test_oversized_envelope_rejected_before_reading(self):
        self.handler.headers = {'Content-Length': str(6 * LIMIT + 2049)}
        self.transfer()
        self.handler.json_response.assert_called_once_with(413, {'error':'clipboard_text_size'}, close=True)
        self.handler.rfile.read1.assert_not_called()

    def test_disconnect_stops_response_after_first_chunk(self):
        self.owner.clipboard.return_value = {'text':'a'*LIMIT}
        self.handler.wfile.write.side_effect = lambda data: self.connection.stop.set()
        self.request(b'{"lease":"first","sequence":1,"operation":"receive"}')
        self.handler.send_response.assert_called_once_with(200)
        self.handler.server.activity.assert_called_once_with(self.connection)
        self.handler.wfile.write.assert_called_once()
        self.assertTrue(0 < len(self.handler.wfile.write.call_args.args[0]) < LIMIT)
        self.handler.json_response.assert_not_called()
