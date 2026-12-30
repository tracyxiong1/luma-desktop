"""The server, never the browser or transport, decides when control expires."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from unittest.mock import Mock, patch

from remote.collaboration import Collaboration
from remote.idle_policy import IdlePolicy, connection_digest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'
LEASE = '1' * 36
HOST, GUEST = 'a' * 32, 'b' * 32


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.idle = IdlePolicy(12, 4, lambda: self.now)
        self.assertTrue(self.idle.start(LEASE, HOST))

    def test_warning_boundary_and_no_late_extension(self):
        for self.now in range(101, 109):
            self.assertEqual(self.idle.remaining(), (112 - self.now) * 1000)
        self.now = 111.9999
        self.assertEqual(self.idle.remaining(), 1)
        self.now = 112
        self.assertEqual(self.idle.remaining(active=True), 0)
        self.assertTrue(self.idle.expired())

    def test_sustained_input_then_offline(self):
        for _ in range(1000):
            self.now += 11
            self.assertEqual(self.idle.remaining(active=True), 12000)
        digest = connection_digest(LEASE)
        self.now += 5
        self.assertFalse(self.idle.start('other', GUEST, digest))
        self.assertFalse(self.idle.session(digest)['expired'])
        self.assertTrue(self.idle.start('next', HOST, digest))
        self.assertEqual(self.idle.remaining(), 7000)
        self.assertTrue(self.idle.session(digest)['unknown'])
        self.assertFalse(self.idle.start('replay', HOST, digest))
        self.now += 7
        self.assertTrue(self.idle.session(connection_digest('next'))['expired'])
        self.assertFalse(self.idle.start('late', HOST, connection_digest('next')))
        self.assertTrue(self.idle.start('manual', HOST))
        self.assertEqual(self.idle.remaining(), 12000)

    def test_timeout_during_delegation_ends_preview_and_reservations(self):
        room = Collaboration(lambda: self.now)
        output = (2, 1, None)
        room.joined(HOST)
        room.update(GUEST, 'control', {}, output)
        room.update(HOST, 'allow', dict(request=room.request.key), output)
        room.closed()
        room.joined(GUEST)
        self.assertTrue(room.delegated)
        room.update(GUEST, 'frame', dict(stream=room.stream, configuration=1, image='pixels'), output)
        self.assertIsNotNone(room.annotations)
        room.closed(timed_out=True)
        self.assertFalse(room.delegated)
        self.assertFalse(any((room.frame, room.annotations, room.handoff, room.observer, room.controller)))
        self.assertFalse(room.idle(HOST, True)['reserved'])


@unittest.skipUnless(RUNTIME.is_file(), 'requires the prepared remote runtime')
class GatewayIdleTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), *sys.path]):
            from gateway import Connection, FileTransfer, GatewayServer, Handler
            self.transfer = FileTransfer
        self.now = 0
        self.server = server = object.__new__(GatewayServer)
        server.state_lock = Lock()
        server.room = Collaboration(lambda: self.now)
        server.room.joined('first/'+HOST)
        server.idle = IdlePolicy(10, 3, lambda: self.now)
        server.idle.start(LEASE, 'first/'+HOST)
        server.connection = Connection(LEASE, viewer='first/'+HOST, login='first', idle=server.idle, lease=object())
        server.input_owner = Mock()
        server.input_owner.video_state.return_value = (1, 2, None)
        server.logins = Mock()
        server.browser = None
        server.attention = Mock()
        self.handler = object.__new__(Handler)
        self.handler.server = server
        self.handler.current_login = Mock(return_value='first')
        self.handler.json_response = lambda code, data, **_: (code, data)

    def test_continue_requires_current_controller_and_live_deadline(self):
        self.now = 7
        check = self.handler.idle_status
        self.assertEqual(check(dict(lease=LEASE)), (200, dict(remaining_ms=3000, warning=3)))
        self.assertEqual(check({'lease': LEASE, 'continue': 1})[0], 400)
        self.assertEqual(check({'lease': '2'*36, 'viewer': HOST, 'continue': True})[0], 409)
        self.assertEqual(check({'lease': LEASE, 'viewer': GUEST, 'continue': True})[0], 409)
        self.assertEqual(check({'lease': LEASE, 'continue': True})[0], 409)
        self.assertEqual(self.server.idle.remaining(), 3000)
        resume = {'lease': LEASE, 'viewer': HOST, 'continue': True}
        self.handler.current_login.return_value = 'other'
        self.assertEqual(check(resume)[0], 409)
        self.handler.current_login.return_value = 'first'
        self.assertEqual(check(resume)[1]['remaining_ms'], 10000)
        self.now = 17
        self.assertEqual(check(resume), (409, dict(error='idle_timeout')))
        self.server.connection = None
        self.assertEqual(check(resume), (409, dict(error='idle_timeout')))

    def test_upload_cannot_publish_after_deadline(self):
        with TemporaryDirectory() as directory:
            server = self.server
            server.stopping = Event()
            root = Path(directory)/'files'
            server.files = self.transfer(root)
            server.files.prepare()
            server.input_owner.transfer_generation.return_value = 1
            handler = self.handler
            handler.path = '/files/upload'
            handler.connection = Mock()
            handler.headers = {'Content-Type': 'application/octet-stream', 'X-Luma-Name': 'sample',
                               'Content-Length': '1'}
            def receive(size):
                self.now = 10
                return b'x'

            handler.rfile = Mock(read1=receive)
            handler.json_response = Mock()
            handler.file_operation(LEASE, {})
            handler.json_response.assert_called_once_with(409, dict(error='idle_timeout'), close=True)
            self.assertFalse((root/'Inbox/sample').exists())

    def test_only_owner_consent_counts_not_frames_status_or_guest_ink(self):
        post = self.handler.collaborate
        room = self.server.room
        self.now = 4
        post(dict(viewer=GUEST, action='watch'))
        post(dict(viewer=HOST, lease=LEASE, action='status'))
        self.assertEqual(self.server.idle.remaining(), 6000)
        post(dict(viewer=HOST, lease=LEASE, action='allow', request=room.request.key))
        self.assertEqual(self.server.idle.remaining(), 10000)
        self.now = 12
        post(dict(viewer=HOST, lease=LEASE, action='frame', stream=room.stream, configuration=2, image='/9j/abc'))
        self.assertTrue(post(dict(viewer=GUEST, action='annotate', board=room.annotations.key,
                                  sequence=1, lines=[[0, 0]], spot=[]))[1]['accepted'])
        self.assertEqual(self.server.idle.remaining(), 2000)
        old = self.server.connection
        room.reserve(GUEST, True)
        self.assertFalse(self.server.activity(old))
        self.assertEqual(self.handler.idle_status({'lease': LEASE, 'viewer': HOST, 'continue': True})[0], 409)
        self.server.connection = None
        self.assertFalse(self.server.activity(old))
        self.assertEqual(self.server.idle.remaining(), 2000)
