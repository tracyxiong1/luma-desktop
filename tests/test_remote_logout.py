"""Exercise browser login and logout on a private loopback gateway with no desktop."""
from base64 import b64encode
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sys
import tempfile
from threading import BoundedSemaphore, Event, Lock, Thread
import unittest
from unittest.mock import Mock, patch
import uuid


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'


@unittest.skipUnless(RUNTIME.is_file(), 'requires the prepared remote runtime')
class RemoteLogoutTest(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), *sys.path]):
            import gateway

        class Viewer(gateway.Handler):
            # Use real HTTP and WebSocket admission. Stand in only for the
            # desktop pump, whose media and input share this stop signal.
            def new_websocket_client(self):
                connection = self.connection_context
                connection.lease = object()
                connection.socket = self.request.socket
                self.server.connected.set()
                connection.stop.wait(5)

        run = tempfile.TemporaryDirectory(dir=ROOT/'.local')
        self.addCleanup(run.cleanup)
        server = self.server = ThreadingHTTPServer(('127.0.0.1', 0), Viewer)
        self.addCleanup(server.server_close)
        server.run = Path(run.name)
        server.secret = secrets.token_urlsafe(32)
        server.logins = gateway.BrowserLogins(server.run, server.secret)
        server.cookie_name = 'luma_session_' + str(server.server_port)
        server.https_host = server.password_login = server.connection = None
        server.state_lock, server.connection_lock = Lock(), Lock()
        server.connected, server.stopping = Event(), Event()
        server.room = gateway.Collaboration()
        server.idle = None
        server.attention = Mock()
        server.follow_window = server.ime = server.interactive_preview = False
        server.transfers = gateway.TransferPermissions(False, False, False, False)
        server.clipboard_image = False
        server.clipboard_text_slots = BoundedSemaphore(2)
        server.audio = server.microphone = server.video = server.files = server.reveal = None
        server.auth_plugin = server.token_plugin = server.last_transport = server.browser = None
        server.input_owner = Mock()
        server.input_owner.refresh.return_value = dict(input_ready=True, input_state='fenced', remote_input={})
        server.input_owner.status.return_value = {}
        server.input_owner.video_state.return_value = (1, 2, None)
        thread = Thread(target=server.serve_forever, args=(.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.origin = 'http://127.0.0.1:' + str(server.server_port)

    def request(self, path, cookie='', data=None, *, status=200, origin=None):
        client = HTTPConnection(*self.server.server_address, timeout=3)
        headers = {'Host': self.origin.split('://')[1], 'Origin': origin or self.origin,
                   'Cookie': cookie, 'Content-Type': 'application/json'}
        try:
            if data is None:
                client.request('GET', path, headers=headers)
            else:
                client.request('POST', path, json.dumps(data), headers)
            with client.getresponse() as response:
                self.assertEqual(response.status, status)
                return json.loads(response.read()), SimpleCookie(response.getheader('Set-Cookie', ''))
        finally:
            client.close()

    def login(self, cookie='', **data):
        session, cookies = self.request('/session', cookie, data or dict(token=self.server.secret))
        self.assertTrue(session['authenticated'])
        return next(iter(cookies.values())).OutputString(attrs=[])

    def connect(self, cookie, viewer=None, *, status=101):
        client = HTTPConnection(*self.server.server_address, timeout=3)
        self.addCleanup(client.close)
        lease = str(uuid.uuid4())
        viewer = viewer or secrets.token_hex(16)
        path = f'/websocket?lease={lease}&viewer={viewer}'
        headers = {'Origin': self.origin, 'Cookie': cookie, 'Connection': 'Upgrade', 'Upgrade': 'websocket',
                   'Sec-WebSocket-Version': '13', 'Sec-WebSocket-Key': b64encode(secrets.token_bytes(16)).decode()}
        client.request('GET', path, headers=headers)
        with client.getresponse() as response:
            self.assertEqual(response.status, status)
            if status != 101:
                return
        self.assertTrue(self.server.connected.wait(2))
        self.server.connected.clear()
        connection = self.server.connection
        self.addCleanup(connection.stop.set)
        return connection, viewer

    def test_idle_only_counts_authorized_transfers(self):
        from gateway import GatewayServer, IdlePolicy, TransferPermissions

        now = 0
        server = self.server
        server.idle = IdlePolicy(10, 3, lambda: now)
        server.activity = GatewayServer.activity.__get__(server)
        server.files = object()
        server.input_owner.clipboard.return_value = {}
        cookie = self.login()
        connection, _ = self.connect(cookie)
        request = dict(lease=connection.browser_lease)
        now = 7
        server.transfers = TransferPermissions(False, True, True, False)
        self.request('/files/upload', cookie, request, status=403)
        self.request('/clipboard', cookie, dict(request, operation='receive'), status=403)
        server.transfers = TransferPermissions(True, False, True, False)
        self.request('/files/list', cookie, request, status=403)
        self.assertEqual(server.idle.remaining(), 3000)
        self.request('/clipboard', cookie, dict(request, operation='send', sequence=1, text='fixture'))
        self.assertEqual(server.idle.remaining(), 10000)

    def test_idle_continuation_requires_live_controller_and_login(self):
        from gateway import IdlePolicy

        cookie, other = self.login(), self.login()
        self.assertNotIn('idle', self.request('/session', cookie)[0])
        now = 0
        self.server.idle = IdlePolicy(10, 3, lambda: now)
        connection, viewer = self.connect(cookie)
        lease = connection.browser_lease
        resume = {'lease': lease, 'viewer': viewer, 'continue': True}
        now = 7
        self.request('/idle', '', resume, status=403)
        self.request('/idle', other, resume, status=409)
        self.request('/idle', cookie, {**resume, 'continue': 1}, status=400)
        self.request('/idle', cookie, {**resume, 'viewer': secrets.token_hex(16)}, status=409)
        self.request('/idle', cookie, {**resume, 'lease': str(uuid.uuid4())}, status=409)
        self.assertEqual(self.request('/idle', cookie, dict(lease=lease))[0], dict(remaining_ms=3000, warning=3))
        self.assertEqual(self.request('/idle', cookie, resume)[0]['remaining_ms'], 10000)
        now = 17
        self.assertEqual(self.request('/idle', cookie, resume, status=409)[0], dict(error='idle_timeout'))
        connection.stop.set()
        self.assertTrue(connection.done.wait(2))
        self.assertEqual(self.request('/idle', cookie, resume, status=409)[0], dict(error='idle_timeout'))
        self.request('/logout', cookie, {})
        self.request('/idle', cookie, resume, status=403)

    def test_link_login_survives_disconnect_and_restart_until_logout(self):
        from gateway import BrowserLogins

        cookie = self.login()
        other = self.login()
        connection, _ = self.connect(cookie)
        self.request('/disconnect', cookie, dict(lease=connection.browser_lease), status=202)
        self.assertTrue(connection.done.wait(2))
        self.server.logins = BrowserLogins(self.server.run, self.server.secret)
        login_id = self.request('/session', cookie)[0]['login_id']
        self.request('/logout', cookie, {}, origin='https://elsewhere.invalid', status=403)
        self.assertTrue(self.request('/session', cookie)[0]['authenticated'])
        _, expired = self.request('/logout', cookie, dict(login_id=login_id))
        self.assertEqual(expired[self.server.cookie_name]['max-age'], '0')
        self.request('/logout', cookie, dict(login_id=login_id))  # retry after a lost response
        self.request('/logout', data={})
        self.server.logins = BrowserLogins(self.server.run, self.server.secret)
        self.request('/session', cookie, status=401)
        self.assertTrue(self.request('/session', other)[0]['authenticated'])
        fresh = self.login()
        self.request('/logout', fresh, dict(login_id=login_id), status=409)
        self.assertTrue(self.request('/session', fresh)[0]['authenticated'])
        # Replacing the whole desktop must still invalidate prior logins.
        self.server.secret = secrets.token_urlsafe(32)
        self.server.logins = BrowserLogins(self.server.run, self.server.secret)
        self.request('/session', fresh, status=401)

    def test_logout_storage_failure_preserves_retry(self):
        cookie = self.login()
        with patch.object(self.server.logins, 'save_links', side_effect=OSError):
            result, expired = self.request('/logout', cookie, {}, status=503)
        self.assertEqual(result['error'], 'logout_failed')
        self.assertFalse(expired)
        self.assertTrue(self.request('/session', cookie)[0]['authenticated'])
        self.request('/logout', cookie, {})
        self.request('/session', cookie, status=401)

    def test_logout_during_password_check_does_not_restore_the_login(self):
        cookie = self.login()

        def finish_check(_password):
            self.request('/logout', cookie, {})
            return 200

        self.server.password_login = Mock()
        self.server.password_login.verify.side_effect = finish_check
        _, headers = self.request('/session', cookie, dict(password=secrets.token_urlsafe(24)), status=409)
        self.assertFalse(headers)
        self.request('/session', cookie, status=401)

    def test_logout_during_readiness_check_cancels_pending_admission(self):
        cookie = self.login()

        def logout_before_ready():
            self.request('/logout', cookie, {})
            return self.server.input_owner.refresh.return_value

        self.server.input_owner.refresh.side_effect = logout_before_ready
        self.connect(cookie, status=409)
        self.assertIsNone(self.server.connection)
        self.assertFalse(self.server.connected.is_set())

    def allow(self, host, observer, action):
        connection, viewer = self.connect(host)
        guest = dict(viewer=secrets.token_hex(16), action=action)
        self.request('/collaboration', observer, guest)
        owner = dict(viewer=viewer, lease=connection.browser_lease, action='status')
        request = self.request('/collaboration', host, owner)[0]['request']
        self.request('/collaboration', host, dict(owner, action='allow', request=request))
        return connection, owner, dict(guest, action='status')

    def test_host_logout_ends_delegation_without_signing_out_the_guest(self):
        host, guest = self.login(), self.login()
        connection, owner, recipient = self.allow(host, guest, 'control')
        self.request('/disconnect', host, dict(lease=owner['lease']), status=202)
        self.assertTrue(connection.done.wait(2))
        delegate, _ = self.connect(guest, recipient['viewer'])
        self.request('/logout', host, {})
        self.assertTrue(delegate.done.wait(2))
        self.assertFalse(self.request('/session', guest)[0]['busy'])
        self.request('/session', host, status=401)

    def test_logout_stops_only_the_matching_connection_and_preview(self):
        host, observer = self.login(), self.login()
        connection, owner, guest = self.allow(host, observer, 'watch')
        self.assertEqual(self.request('/collaboration', observer, guest)[0]['role'], 'watching')
        self.request('/logout', observer, {})
        self.request('/collaboration', observer, guest, status=403)
        self.assertFalse(self.request('/collaboration', host, owner)[0]['sharing'])
        self.assertFalse(connection.stop.is_set())
        self.server.input_owner.mark_retiring.assert_not_called()
        # Opening the private link in another tab keeps both tabs in scope.
        second_tab = self.login(host)
        self.request('/logout', second_tab, {})
        self.assertTrue(connection.done.wait(2))
        self.server.input_owner.mark_retiring.assert_called_once_with(connection.lease, 'client_disconnect')
        self.request('/session', host, status=401)

    def test_password_logout_expires_only_that_browser_at_the_https_origin(self):
        from remote_password import PasswordLogin, set_password

        password = secrets.token_urlsafe(24)
        path = self.server.run/'password.json'
        with patch('getpass.getpass', return_value=password):
            set_password(path)
        self.server.password_login = PasswordLogin(path)
        self.server.https_host = 'desk.example'
        self.server.https_origin = self.origin = 'https://desk.example'
        cookie, other = self.login(password=password), self.login(password=password)
        result, expired = self.request('/logout', cookie, {})
        self.assertFalse(result['authenticated'])
        deletion = expired['__Host-' + self.server.cookie_name]
        self.assertTrue(deletion['secure'] and deletion['httponly'])
        self.assertEqual((deletion['path'], deletion['max-age']), ('/', '0'))
        self.assertTrue(self.request('/session', cookie, status=401)[0]['password_login'])
        self.assertTrue(self.request('/session', other)[0]['authenticated'])
        fresh = self.login(password=password)
        self.request('/logout', self.login(fresh), {})
        self.request('/session', fresh, status=401)
        self.assertTrue(self.request('/session', other)[0]['authenticated'])
