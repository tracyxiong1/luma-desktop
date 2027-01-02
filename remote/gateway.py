#!/usr/bin/env python3
"""Loopback-only authenticated access to one private Luma output."""
import argparse
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
import fcntl
from functools import lru_cache
import gzip
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import sys
import tempfile
import threading
import time
import warnings
from urllib.parse import parse_qs, quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if not (ROOT / '.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py').is_file():
    raise SystemExit('Run scripts/bootstrap-remote.sh before starting the remote gateway')
sys.path.insert(0, str(ROOT / '.local/remote/usr/lib/python3/dist-packages'))
sys.path.insert(0, str(ROOT / 'scripts'))
with warnings.catch_warnings():
    # BoundedWebSocket supplies its own mask operation, including on hosts
    # where the optional upstream accelerator isn't installed.
    warnings.filterwarnings('ignore', "no 'numpy' module, HyBi protocol will be slower$",
                            UserWarning, r'websockify\.websocket$')
    from websockify.websocketproxy import LibProxyServer, ProxyRequestHandler
    from websockify.websocket import WebSocketWantReadError, WebSocketWantWriteError
from clipboard_buffer import clipboard_buffer, load_payload, store_payload
from clipboard_png import MAX_BYTES as PNG_MAX_BYTES, check_png
from collaboration import Collaboration
from assistance import ACTIONS as ASSISTANCE_ACTIONS, Attention
from browser_bridge import BrowserBridge
from browser_logins import BrowserLogins
from idle_policy import IdlePolicy, connection_digest
from input_owner import CLIPBOARD_MAX_BYTES, TEXT_INPUT_MAX_BYTES, InputOwner, OwnerError
from remote_audio import (AUDIO_FORMAT, AUDIO_PROFILES, VOICE_AUDIO_FORMAT, MICROPHONE_FORMAT, MICROPHONE_FRAME_BYTES,
                          AudioRuntime, AudioUnavailable, read_frame)
from remote_files import (CAPABILITY, MAX_BATCH_BYTES, MAX_DIRECTORY_MANIFEST_BYTES, MAX_FILE_BYTES,
                          MAX_NAME_BYTES, MAX_OUTBOX_LIST_REQUEST, TRANSFER_BUDGET_BYTES_PER_SECOND, FileError, FileTransfer,
                          blocks, check_name, check_offer, check_upload_offer, read_directory_manifest, revision)
from remote_idle_options import add_idle_options, idle_seconds
from remote_origin import https_origin
from remote_password import PasswordLogin
from transfer_options import add_transfer_options
from transfer_permissions import FILE_ARCHIVES, FILE_ROUTES, FILE_UPLOADS, TransferPermissions
from transport import BoundedWebSocket, BROWSER_LIMITS, DeliveryTrace, Expired, LIMITS, proxy
from remote_video import MAX_OFFER, RemoteVideo, TurnRelay

# JSON can represent a single ASCII byte as six bytes (a Unicode escape).
CLIPBOARD_REQUEST_BYTES = 6 * CLIPBOARD_MAX_BYTES + 2048
MICROPHONE_LOCK_CLOSE_GRACE = .35
MICROPHONE_TRACE_LIMIT = 512
VIEWER_ASSETS = ('/viewer.js', '/i18n.js', '/logout.js', '/toolbar.js', '/collaboration.js', '/canvas-damage.js', '/connection-health.js',
                 '/secondary-window.js', '/secondary-view.js',
                 '/quick-clipboard.js', '/clipboard-pages.js',
                 '/wheel-input.js', '/audio.js', '/files.js', '/transfer-capabilities.js', '/quality.js', '/annotations.js',
                 '/touchpad.js', '/touchpad-pointer.js',
                 '/idle.js', '/text-input.js', '/shortcuts.js', '/video.js', '/microphone.js', '/microphone-processor.js', '/style.css')
LOGIN_WALLPAPER = '/blue-hour.jpg'


def save_microphone_delivery(run, trace):
    # Publish a complete trace once per recording, after releasing the microphone.
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=run, prefix='remote-microphone-delivery-',
                                         suffix='.tmp') as stream:
            json.dump(trace, stream, separators=(',', ':'))
            stream.write('\n')
            stream.flush()
            os.link(stream.name, Path(stream.name).with_suffix('.json'))
    except (OSError, ValueError, TypeError):
        pass


def text_asset(path):
    return path in VIEWER_ASSETS or (path.startswith('/novnc/') and path.endswith(('.js', '.css')))


def asset_encoding(header):
    weights = {}
    for item in header.lower().split(','):
        coding, *parameters = item.split(';')
        coding = coding.strip()
        if coding not in ('gzip', 'identity', '*'):
            continue
        quality = 1.0
        for parameter in parameters:
            key, _, value = parameter.partition('=')
            if key.strip() == 'q':
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        weights[coding] = quality if 0 <= quality <= 1 else 0.0
    gzip_weight = weights.get('gzip', weights.get('*', 0))
    identity_weight = weights.get('identity')
    identity_allowed = identity_weight > 0 if identity_weight is not None else weights.get('*') != 0
    return gzip_weight > 0 and (identity_weight is None or gzip_weight >= identity_weight), identity_allowed


@lru_cache(maxsize=64)
def gzip_asset(data):
    return gzip.compress(data, compresslevel=6, mtime=0)


class ControlConnectionLost(Exception):
    pass


class PasswordChanged(Exception):
    pass


class GatewayServer(LibProxyServer):
    # A replacement gateway can bind the same port while old TCP connections
    # finish closing. A live listener still owns the port exclusively.
    allow_reuse_address = True

    def service_actions(self):
        super().service_actions()
        # The supervisor restarts the gateway while keeping the desktop alive.
        # Retire established connections as well as the previous login cookies.
        if self.password_login and self.password_login.changed():
            raise PasswordChanged()
        with self.state_lock:
            expired = self.connection is not None and self.connection.expired()
            self.room.expire()
            self.attention(self.room.assistance)
            retire = self.connection if expired or self.room.retiring() else None
        if retire is not None and not retire.stop.is_set():
            try:
                stop_connection(self, retire, 'idle_timeout' if expired else 'client_disconnect')
            except OwnerError as error:
                # The pump can finish retirement between the deadline check
                # and mark_retiring. A newer lease must remain untouched.
                if error.reason != 'stale_connection':
                    raise
        if self.input_owner.control_connection_lost():
            raise ControlConnectionLost()

    def activity(self, connection):
        # A slow operation can finish after a handoff. Never credit the next
        # controller, or allow late input to revive an expired connection.
        if not self.idle:
            return True
        with self.state_lock:
            if (self.connection is not connection or connection.stop.is_set() or
                    self.room.controller != connection.viewer or self.room.handoff):
                return False
            return bool(self.idle.remaining(active=True))

    def begin_audio(self, stream, replace):
        with self.audio_condition:
            previous = self.audio_stream
            if self.audio_replacing:
                raise OwnerError('audio_busy', 409)
            if replace:
                if (previous is None or previous.connection is not stream.connection
                        or previous.playback != stream.playback or previous.profile != 'stereo'):
                    raise OwnerError('audio_handoff', 409)
                self.audio_replacing = True
                previous.retire.set()
                try:
                    if not self.audio_condition.wait_for(lambda: self.audio_stream is None, timeout=1):
                        raise OwnerError('audio_busy', 409)
                finally:
                    self.audio_replacing = False
            elif previous is not None:
                raise OwnerError('audio_busy', 409)
            self.audio_stream = stream

    def finish_audio(self):
        with self.audio_condition:
            self.audio_stream = None
            self.audio_condition.notify_all()


def pixel_cache_mode(query):
    # The original v3 pixel envelope has no repeat references. Missing,
    # duplicate and unknown options must never enable a new wire format.
    options = parse_qs(query, keep_blank_values=True)
    mode = options.get('pixel')
    return int(mode[0]) if options.get('images') == ['3'] and mode in (['1'], ['2']) else 0


def wants_binary_probe_reply(query):
    options = parse_qs(query, keep_blank_values=True)
    return (BROWSER_LIMITS.get('binary_probe_reply') is True and options.get('images') == ['3']
            and all(options.get(key) == ['1'] for key in ('receipt', 'interactive', 'echo')))


@dataclass
class Connection:
    browser_lease: str
    viewer: str = ''
    login: str | None = None
    receipts: bool = False
    image_cache: int = 0
    interactive: bool = False
    capture_frame_required: bool = False
    stop: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    lease: object = None
    socket: object = None
    video_sequence: int = 0
    microphone_active: threading.Event = field(default_factory=threading.Event)
    uploads: dict = field(default_factory=dict)
    idle: IdlePolicy | None = None
    image_cache_pixel: int = 0
    binary_probe_reply: bool = False

    def expired(self):
        return self.idle is not None and self.idle.expired()


@dataclass
class AudioStream:
    connection: Connection
    profile: str
    playback: str | None
    retire: threading.Event = field(default_factory=threading.Event)


def stop_connection(server, connection, reason='client_disconnect'):
    # Wake the pump so it can quarantine the lease and reap its media worker.
    connection.stop.set()
    server.input_owner.wake_pump()
    with server.state_lock:
        lease, raw_socket = connection.lease, connection.socket
    try:
        if lease is not None:
            server.input_owner.mark_retiring(lease, reason)
    finally:
        if raw_socket is not None:
            try:
                raw_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def stop_video(server, connection):
    if server.video:
        try:
            server.video.stop(connection)
        except OwnerError as error:
            server.record_event('video_cleanup_pending', reason=error.reason)


def browser_viewer(login, viewer):
    # Keep the viewer identifier private to its login across requests, previews
    # and handoffs. Clients without a viewer cannot participate in collaboration.
    return login + '/' + viewer if viewer else ''


class Handler(ProxyRequestHandler):
    SocketClass = BoundedWebSocket
    timeout = 5

    def log_message(self, _format, *_args):
        # Never put URLs, cookies, tokens or desktop input into logs.
        pass

    @property
    def proxy_origin(self):
        if self.headers.get('Host', '') == self.server.https_host:
            return self.server.https_origin
        return None

    @property
    def session_cookie_name(self):
        name = self.server.cookie_name
        return '__Host-' + name if self.proxy_origin else name

    def allowed_origin(self):
        if self.proxy_origin:
            return self.headers.get('Origin') == self.proxy_origin
        host = self.headers.get('Host', '')
        try:
            local = urlsplit('http://' + host).hostname in ('127.0.0.1', 'localhost', '::1')
        except ValueError:
            return False
        return local and self.headers.get('Origin') == 'http://' + host

    def session_cookie(self):
        try:
            cookies = SimpleCookie(self.headers.get('Cookie', ''))
            return cookies[self.session_cookie_name].value
        except (KeyError, ValueError, CookieError):
            return None

    def current_login(self):
        cookie = self.session_cookie()
        return self.server.logins.lookup(cookie) if cookie else None

    def set_cookie(self, value):
        cookie = self.session_cookie_name + '=' + value + '; HttpOnly; SameSite=Strict; Path=/'
        if self.proxy_origin:
            cookie += '; Secure'
        if not value:
            cookie += '; Max-Age=0'
        return cookie

    def logout(self, data):
        login = self.current_login()
        if login:
            if data.get('login_id', login) != login:
                return self.json_response(409, {'error': 'login_changed'})
            try:
                self.server.logins.revoke(login)
            except OSError:
                return self.json_response(503, {'error': 'logout_failed'})
            with self.server.state_lock:
                retire = self.server.room.leave_login(login)
                connection = self.server.connection
                if connection and (connection.login == login or retire):
                    connection.stop.set()
                else:
                    connection = None
                self.server.attention(self.server.room.assistance)
            if connection:
                try:
                    stop_connection(self.server, connection)
                except OwnerError as error:
                    # The pump may have finished retiring this very lease.
                    if error.reason != 'stale_connection':
                        return self.json_response(error.status, {'error': error.reason})
        return self.json_response(200, {'authenticated': False}, self.set_cookie(''))

    def json_response(self, code, value, cookie=None, *, close=False):
        if isinstance(value, dict) and isinstance(value.get('remote_input'), dict):
            # A second authenticated window needs readiness, never the
            # active browser's input/control handle.
            value = dict(value, remote_input={k: v for k, v in value['remote_input'].items() if k != 'browser_lease'})
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if close:
            self.close_connection = True
            self.send_header('Connection', 'close')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        # The root document is a static shell. Pagehide tears down its live
        # connection and clears the clipboard dialog before history restoration.
        viewer = self.command == 'GET' and urlsplit(self.path).path == '/'
        self.send_header('Cache-Control', 'private, no-cache' if viewer else 'no-store')
        if self.command == 'GET' and text_asset(urlsplit(self.path).path):
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        connect_sources = "'self'"
        if self.proxy_origin:
            connect_sources += ' wss://' + self.server.https_host
        self.send_header('Content-Security-Policy', f"default-src 'self'; connect-src {connect_sources}; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        super().end_headers()

    def lease_connection(self, browser_lease):
        with self.server.state_lock:
            connection = self.server.connection
            if (connection is None or connection.browser_lease != browser_lease or
                    connection.stop.is_set() or connection.lease is None):
                raise OwnerError('stale_connection', 409)
            if connection.expired():
                raise OwnerError('idle_timeout', 409)
            return connection

    def idle_status(self, data):
        lease = data.get('lease')
        resume = data.get('continue', False)
        viewer = data.get('viewer', '')
        login = self.current_login()
        if not login:
            return self.json_response(403, {'error': 'authentication'})
        if (not self.server.idle or not isinstance(lease, str) or not re.fullmatch(r'[0-9a-f-]{36}', lease)
                or not isinstance(viewer, str) or set(data) - {'lease', 'continue', 'viewer'} or type(resume) is not bool):
            return self.json_response(400, {'error': 'request'})
        with self.server.state_lock:
            idle, connection = self.server.idle, self.server.connection
            room = self.server.room
            if idle.digest == connection_digest(lease) and idle.expired():
                result = dict(error='idle_timeout')
            elif (not connection or connection.browser_lease != lease or connection.stop.is_set()
                  or room.controller != connection.viewer or room.handoff or not connection.lease
                  or connection.login != login or not self.server.logins.active(login)
                  or resume and (not viewer or browser_viewer(login, viewer) != connection.viewer)
                  or not self.server.input_owner.pump_allowed(connection.lease)):
                result = dict(error='stale_connection')
            else:
                remaining = idle.remaining(active=resume)
                result = (dict(remaining_ms=remaining, warning=idle.warning) if remaining
                          else dict(error='idle_timeout'))
        return self.json_response(409 if 'error' in result else 200, result)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path == '/output':
            lease = parse_qs(url.query).get('lease', [''])[0]
            if not self.current_login():
                return self.json_response(409, {'error': 'stale_connection'})
            try:
                connection = self.lease_connection(lease)
                topology = self.server.input_owner.output(connection.lease)
            except OwnerError as error:
                return self.json_response(error.status, {'error': error.reason})
            return self.json_response(200, {**topology, 'scales': [1, 1.25, 1.5, 2]})
        if path == '/session':
            login = self.current_login()
            authenticated = login is not None
            input_state = self.server.input_owner.refresh() if authenticated else {}
            query = parse_qs(url.query) if authenticated else {}
            previous_lease = query.get('previous_lease', [''])[0]
            previous_digest = query.get('previous_connection_digest', [''])[0]
            with self.server.state_lock:
                connection = self.server.connection
                if authenticated and not self.server.logins.active(login):
                    authenticated = False
                viewer = self.headers.get('X-Luma-Viewer')
                reserved = authenticated and self.server.room.reserved(
                    browser_viewer(login, viewer), lock_pending=input_state['remote_input'].get('lock_pending'))
                state = {'authenticated': authenticated, 'busy': connection is not None or reserved,
                         'ime': self.server.ime}
                if not authenticated and self.server.password_login:
                    state = {'authenticated': False, 'password_login': True}
                if authenticated:
                    state.update(input_state, login_id=login, password_login=bool(self.server.password_login))
                    state['collaboration'] = True
                    if previous_lease:
                        state['previous_connection'] = connection is not None and connection.browser_lease == previous_lease
                    elif previous_digest:
                        state['previous_connection'] = (connection is not None and previous_digest ==
                            connection_digest(connection.browser_lease))
                    if self.server.idle:
                        previous = connection_digest(previous_lease) if previous_lease else previous_digest
                        state['idle'] = self.server.idle.session(previous)
                    state['follow_window'] = self.server.follow_window
                    grants = self.server.transfers
                    state['clipboard'] = grants.clipboard_capability(self.server.clipboard_image)
                    state['audio'] = AUDIO_FORMAT if self.server.audio else None
                    state['audio_voice'] = VOICE_AUDIO_FORMAT if self.server.audio else None
                    state['audio_handoff'] = self.server.audio is not None
                    if self.server.video:
                        state['video'] = self.server.video.capability
                    state['microphone'] = MICROPHONE_FORMAT if self.server.microphone else None
                    state['files'] = grants.file_capability() if self.server.files else None
                    state['file_reveal'] = (state['files'] is not None and grants.upload
                                            and self.server.reveal is not None)
                    state['text_input'] = {'max_bytes': TEXT_INPUT_MAX_BYTES} if self.server.ime else None
                    browser = BROWSER_LIMITS
                    # Stock X11 capture also uses control input but lacks
                    # the headless exporter's automatic lossless repaint.
                    if self.server.interactive_preview:
                        browser = dict(browser, constrained_scroll_quality=1, fast_scroll_quality=0, recovery_quality=6,
                                       lossless_webp=True, dock_cache=True, dock_sweep_quality=4, named_cursor=True)
                    state['transport'] = {'limits': LIMITS, 'browser': browser,
                                          'last': self.server.last_transport}
            return self.json_response(200 if authenticated else 401, state)
        if path not in ('/', LOGIN_WALLPAPER) and path not in VIEWER_ASSETS and not path.startswith('/novnc/'):
            return self.send_error(404)
        # Small HTTP/1.1 module bodies can stall behind a delayed header
        # ACK. Restore the socket before the next request on this connection.
        peer = self.connection
        if peer.family not in (socket.AF_INET, socket.AF_INET6) or peer.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY):
            return super().do_GET()
        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            super().do_GET()
        finally:
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 0)

    def send_head(self):
        if not text_asset(urlsplit(self.path).path):
            return super().send_head()
        want_gzip, identity_allowed = asset_encoding(','.join(self.headers.get_all('Accept-Encoding', [])))
        target = Path(self.translate_path(self.path))
        if not target.is_file() or (not want_gzip and identity_allowed):
            return super().send_head()
        if not want_gzip:
            return self.send_error(406)
        try:
            with target.open('rb') as source:
                modified = os.fstat(source.fileno()).st_mtime
                data = source.read()
        except OSError:
            return self.send_error(404)
        if 'If-Modified-Since' in self.headers and 'If-None-Match' not in self.headers:
            try:
                since = parsedate_to_datetime(self.headers['If-Modified-Since'])
                if since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)
                if since.tzinfo == timezone.utc and int(modified) <= since.timestamp():
                    self.send_response(304)
                    self.end_headers()
                    return None
            except (TypeError, IndexError, OverflowError, ValueError):
                pass
        encoded = gzip_asset(data)
        compressed = len(encoded) < len(data) or not identity_allowed
        body = encoded if compressed else data
        self.send_response(200)
        self.send_header('Content-Type', self.guess_type(str(target)))
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Last-Modified', self.date_time_string(modified))
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
        self.end_headers()
        return BytesIO(body)

    def do_POST(self):
        if not self.allowed_origin():
            return self.json_response(403, {'error': 'origin'}, close=True)
        files = self.path in FILE_ROUTES
        image = self.path == '/clipboard/png'
        clipboard = image or self.path == '/clipboard'
        audio = self.path == '/audio'
        video = self.path in ('/video/prepare', '/video/offer', '/video/stop', '/video/watch')
        text_input = self.path == '/text-input'
        collaboration = self.path == '/collaboration'
        agent = self.path == '/agent'
        idle = self.path == '/idle'
        protected = files or clipboard or audio or text_input or video or collaboration or agent or idle
        if protected and not self.current_login():
            return self.json_response(403, {'error': 'authentication'}, close=True)
        if files and (self.server.files is None or not self.server.transfers.allows_file(self.path)):
            return self.json_response(403, {'error': 'files_disabled'}, close=True)
        if clipboard and not self.server.transfers.clipboard:
            return self.json_response(403, {'error': 'clipboard_disabled'}, close=True)
        if image and not self.server.clipboard_image:
            return self.json_response(403, {'error': 'clipboard_image_unavailable'}, close=True)
        if clipboard:
            return self.transfer_clipboard(image)
        if audio and self.server.audio is None:
            return self.json_response(403, {'error': 'audio_disabled'}, close=True)
        if video and self.server.video is None:
            return self.json_response(403, {'error': 'video_disabled'}, close=True)
        if text_input and not self.server.ime:
            return self.json_response(403, {'error': 'text_input_disabled'}, close=True)
        if self.path in FILE_UPLOADS:
            return self.file_operation(self.headers.get('X-Luma-Lease'), {})
        previous = self.current_login() if self.path == '/session' else None
        try:
            size = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return self.json_response(400, {'error': 'request'}, close=True)
        limit = (360000 if collaboration else 12288 if agent else MAX_OFFER + 2048 if self.path == '/video/offer' else
                 MAX_OUTBOX_LIST_REQUEST if self.path == '/files/list' else
                 20480 if text_input or self.path == '/files/archive' else 2048)
        if self.headers.get('Transfer-Encoding') or not 0 < size <= limit:
            return self.json_response(413, {'error': 'size'}, close=True)
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, RecursionError):
            return self.json_response(400, {'error': 'request'})
        if not isinstance(data, dict):
            return self.json_response(400, {'error': 'request'})
        if idle:
            return self.idle_status(data)
        if collaboration:
            return self.collaborate(data)
        if agent:
            return self.agent_operation(data)
        if self.path == '/logout':
            return self.logout(data)
        if self.path == '/session':
            login = self.server.password_login
            password = login is not None and 'password' in data
            if password:
                code = login.verify(data['password'])
                if code != 200:
                    return self.json_response(code, {'error': 'authentication'})
            else:
                token = data.get('token', '')
                if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(token, self.server.secret):
                    return self.json_response(403, {'error': 'authentication'})
            try:
                cookie = self.server.logins.issue(self.session_cookie(), private_link=not password, previous=previous)
            except OSError:
                return self.json_response(503, {'error': 'login_failed'})
            if cookie is None:
                return self.json_response(409, {'error': 'login_changed'})
            return self.json_response(200, {'authenticated': True}, self.set_cookie(cookie))
        if self.path in ('/release', '/disconnect') and self.current_login():
            with self.server.state_lock:
                connection = self.server.connection
                matches = connection is not None and connection.browser_lease == data.get('lease')
            if matches:
                try:
                    stop_connection(self.server, connection)
                except OwnerError as error:
                    return self.json_response(error.status, {'error': error.reason})
            elif connection is not None or not self.server.input_owner.retained(data.get('lease')):
                return self.json_response(409, {'error': 'stale_connection'})
            # This is an intent ACK. The pump alone retires and closes target;
            # /session distinguishes browser closure from a completed fence.
            return self.json_response(202, {'disconnecting': True, **self.server.input_owner.status()})
        if audio:
            return self.stream_audio(data.get('lease'), data.get('profile', 'stereo'),
                                     data.get('playback'), data.get('replace', False))
        if video:
            try:
                connection = self.lease_connection(data.get('lease'))
                if self.path == '/video/prepare':
                    return self.json_response(200, self.server.video.prepare(connection, data), close=True)
                if self.path == '/video/offer':
                    return self.json_response(200, self.server.video.start(connection, data), close=True)
                if self.path == '/video/watch':
                    self.server.video.wait_for_stop(connection, data)
                else:
                    self.server.video.stop_attempt(connection, data)
                return self.json_response(200, {'stopped': True}, close=True)
            except OwnerError as error:
                return self.json_response(error.status, {'error': error.reason}, close=True)
        if text_input:
            try:
                connection = self.lease_connection(data.get('lease'))
                result = self.server.input_owner.text_input(
                    connection.lease, data.get('operation'), data.get('ticket'), data.get('text'))
            except OwnerError as error:
                return self.json_response(error.status, {'error': error.reason})
            if data.get('operation') == 'commit':
                self.server.activity(connection)
            return self.json_response(200, result)
        if files:
            return self.file_operation(data.get('lease'), data)
        if self.path == '/output/secondary/window' and self.current_login():
            try:
                connection = self.lease_connection(data.get('lease'))
                generation, configuration = self.server.input_owner.video_state(connection.lease)
                self.lease_connection(data.get('lease'))
            except OwnerError as error:
                return self.json_response(error.status, {'error': error.reason})
            return self.json_response(200, dict(lock_generation=generation, configuration_id=configuration))
        if self.path in ('/output', '/output/secondary', '/output/secondary/rotation') and self.current_login():
            try:
                connection = self.lease_connection(data.get('lease'))
                owner = self.server.input_owner
                guard = self.server.video.output_change(connection) if self.server.video else nullcontext()
                with guard:
                    if self.path == '/output/secondary':
                        reply = owner.set_virtual_secondary_connected(connection.lease, data.get('sequence'),
                                                                     data.get('connected'))
                    elif self.path == '/output/secondary/rotation':
                        reply = owner.set_virtual_secondary_rotation(connection.lease, data.get('sequence'),
                                                                    data.get('rotation'))
                    else:
                        reply = owner.configure_output(connection.lease, data.get('sequence'),
                                                       data.get('width'), data.get('height'), data.get('scale'))
            except OwnerError as error:
                return self.json_response(error.status, {'error': error.reason})
            # Primary geometry is also renegotiated automatically on reconnect.
            if self.path != '/output':
                self.server.activity(connection)
            return self.json_response(202, {'configuration_id': reply['configuration_id']})
        self.json_response(403, {'error': 'authentication'})

    def agent_operation(self, data):
        try:
            if 'browser' in data:
                if not self.server.browser:
                    raise OwnerError('browser_disabled', 403)
                return self.json_response(200, self.server.browser.request(self.server, data))
            connection = self.lease_connection(data.get('lease'))
            with self.server.state_lock:
                room = self.server.room
                if room.handoff or room.assistance or room.controller != connection.viewer or connection.stop.is_set():
                    raise OwnerError('stale_connection', 409)
            if set(data) != {'lease', 'intent'} or not isinstance(data['intent'], dict):
                raise OwnerError('invalid_request', 400)
            self.server.input_owner.window_action(connection.lease, data['intent'])
            self.server.activity(connection)
            return self.json_response(202, dict(sent=True))
        except OwnerError as error:
            return self.json_response(error.status, dict(error=error.reason))

    def collaborate(self, data):
        viewer, action = data.get('viewer'), data.get('action')
        if (not isinstance(viewer, str) or not re.fullmatch(r'[0-9a-f]{32}', viewer)
                or action not in ('status', 'control', 'watch', 'allow', 'decline', 'frame',
                                  'reclaim', 'return', 'withdraw', 'stop', 'annotate', 'annotations',
                                  'clear-annotations', *ASSISTANCE_ACTIONS)):
            return self.json_response(400, {'error': 'request'})
        if action == 'frame':
            image = data.get('image')
            if image is None:
                refresh = data.get('refresh')
                if not isinstance(refresh, str) or not re.fullmatch(r'[0-9a-f]{24}', refresh):
                    return self.json_response(400, {'error': 'frame'})
            elif not isinstance(image, str) or not re.fullmatch(r'/9j/[A-Za-z0-9+/]{2,350000}={0,2}', image):
                return self.json_response(400, {'error': 'image'})
        login = self.current_login()
        if not login:
            return self.json_response(403, {'error': 'authentication'})
        viewer = browser_viewer(login, viewer)
        room, owner = self.server.room, self.server.input_owner
        with self.server.state_lock:
            connection = self.server.connection
            needs_output = room.needs_output(action)
        if connection is None:
            status = owner.refresh()
            with self.server.state_lock:
                ready = (self.server.connection is None and status['input_ready'] and status['input_state'] == 'fenced')
                if not self.server.logins.active(login):
                    result = dict(role='waiting')
                elif self.server.connection is None:
                    result = room.idle(viewer, ready, action, data.get('event'),
                                       lock_pending=status['remote_input'].get('lock_pending'))
                else:
                    result = room.transitioning(viewer)
                if status['input_state'] in ('blocked', 'unavailable'):
                    result = dict(role='blocked')
            return self.json_response(200, result)
        if connection.viewer == viewer and connection.browser_lease != data.get('lease'):
            return self.json_response(409, {'error': 'stale_connection'})
        if not connection.lease or connection.stop.is_set():
            with self.server.state_lock:
                result = room.transitioning(viewer)
            return self.json_response(200, result)
        # Only the live owner needs a lock boundary for pending relative
        # gestures. Reuse the collaboration poll and its lease-checked RPC.
        touchpad = (connection.viewer == viewer and data.get('touchpad') is True
                    and action in ('status', 'frame'))
        if action == 'annotations':
            # Sleep without the room lock. Recheck the output and owner after
            # waking, just as for a preview; never deliver through a handoff.
            with self.server.state_lock:
                waiter = room.annotation_waiter(viewer, data)
            if waiter:
                waiter.wait(1.5)
        output = None
        unavailable = None
        if needs_output or touchpad:
            try:
                output = owner.video_state(connection.lease, foreground=True)
            except OwnerError as error:
                unavailable = error.reason
        with self.server.state_lock:
            if not self.server.logins.active(login):
                result = dict(role='waiting')
            elif connection is not self.server.connection or connection.stop.is_set() or connection.expired():
                result = room.transitioning(viewer)
            elif unavailable or (not output and room.needs_output(action)):
                # Never publish a previous layout or carry consent through
                # a lock. Output RPCs run outside the gateway state lock.
                room.clear_frame()
                if unavailable and unavailable != 'video_layout_pending':
                    room.locked = unavailable == 'video_locked'
                    room.revoke()
                result = dict(role='paused', locked=unavailable == 'video_locked')
            else:
                result = room.update(viewer, action, data, output)
                if touchpad:
                    result['lock_generation'] = output[0]
                if (connection.idle and connection.viewer == viewer and not room.handoff and
                        (action in ('allow', 'decline') and result.get('role') == 'owner' and not result.get('expired')
                         or action in ('annotate', 'clear-annotations') and result.get('accepted'))):
                    connection.idle.remaining(active=True)
                if self.server.browser and (room.assistance or room.handoff):
                    self.server.browser.invalidate()
            self.server.attention(room.assistance)
            retire = connection is self.server.connection and room.retiring()
        if retire and not connection.stop.is_set():
            stop_connection(self.server, connection)
        return self.json_response(200, result)

    def transfer_clipboard(self, image):
        length = self.headers.get('Content-Length', '0')
        if (not re.fullmatch(r'[0-9]{1,10}', length) or self.headers.get('Transfer-Encoding')
                or self.headers.get('Content-Encoding')):
            return self.json_response(400, {'error': 'request'}, close=True)
        size = int(length)
        if image:
            operation = self.headers.get('X-Luma-Clipboard-Operation')
            sequence = self.headers.get('X-Luma-Clipboard-Sequence', '')
            if (operation not in ('send', 'receive') or not re.fullmatch(r'[0-9]{1,16}', sequence)
                    or not 0 < int(sequence) < 2**53):
                return self.json_response(400, {'error': 'request'}, close=True)
            if not self.server.transfers.allows_clipboard(operation):
                return self.json_response(403, {'error': 'clipboard_disabled'}, close=True)
            if operation == 'send':
                if not 45 <= size <= PNG_MAX_BYTES:
                    return self.json_response(413, {'error': 'clipboard_image_size'}, close=True)
                if self.headers.get('Content-Type') != 'image/png':
                    return self.json_response(400, {'error': 'clipboard_image_format'}, close=True)
            elif size:
                return self.json_response(400, {'error': 'request'}, close=True)
        elif not 0 < size <= CLIPBOARD_REQUEST_BYTES:
            return self.json_response(413, {'error': 'clipboard_text_size'}, close=True)

        slots = self.server.clipboard_image_lock if image else self.server.clipboard_text_slots
        if not slots.acquire(blocking=False):
            reason = 'clipboard_image_busy' if image else 'control_busy'
            return self.json_response(409, {'error': reason}, close=True)
        started = False
        self.close_connection = True
        try:
            owner = self.server.input_owner
            if image:
                connection = self.lease_connection(self.headers.get('X-Luma-Lease'))
                lease = connection.lease
                generation = owner.clipboard_generation(lease)
            else:
                # JSON carries both operation and lease. Pin the connection and
                # lock generation without touching the clipboard until authorized.
                with self.server.state_lock:
                    connection = self.server.connection
                    lease = connection.lease if connection else None
                generation = owner.unlocked_generation() if lease else None
            deadline = time.monotonic() + 10
            next_check = time.monotonic() + .05
            self.connection.settimeout(1.5)

            def authorize(force=False):
                nonlocal next_check
                now = time.monotonic()
                if now >= deadline:
                    raise OwnerError('clipboard_read_expired', 408)
                if connection.stop.is_set() or self.server.stopping.is_set() or not owner.pump_allowed(lease):
                    raise OwnerError('stale_connection', 409)
                if force or now >= next_check:
                    if (owner.clipboard_generation(lease) if image else owner.unlocked_generation()) != generation:
                        raise OwnerError('clipboard_locked', 409)
                    next_check = now + .05
                if connection.expired():
                    raise OwnerError('idle_timeout', 409)

            data = bytearray()
            while len(data) < size:
                if generation is not None:
                    authorize()
                elif time.monotonic() >= deadline:
                    raise OwnerError('clipboard_read_expired', 408)
                block = self.rfile.read1(min(65536, size-len(data)))
                if not block:
                    raise OwnerError('request', 400)
                data.extend(block)
            if image:
                authorize()
                with clipboard_buffer() as fd:
                    if operation == 'send':
                        if not check_png(data):
                            raise OwnerError('clipboard_image_format', 400)
                        store_payload(fd, data)
                        authorize()
                    result = owner.clipboard_image(lease, int(sequence), operation, generation, fd)
                    if operation == 'receive':
                        data = load_payload(fd, result.get('size'), 45, PNG_MAX_BYTES)
                        if not check_png(data):
                            raise OwnerError('clipboard_image_format', 422)
            else:
                try:
                    request = json.loads(data.decode())
                except (ValueError, RecursionError):
                    raise OwnerError('request', 400) from None
                if not isinstance(request, dict):
                    raise OwnerError('request', 400)
                operation = request.get('operation')
                if operation not in ('send', 'receive'):
                    raise OwnerError('clipboard_operation', 400)
                if not self.server.transfers.allows_clipboard(operation):
                    raise OwnerError('clipboard_disabled', 403)
                if self.lease_connection(request.get('lease')) is not connection or lease is not connection.lease:
                    raise OwnerError('stale_connection', 409)
                if generation is None:
                    raise OwnerError('clipboard_locked', 409)
                authorize()
                result = owner.clipboard(lease, request.get('sequence'), operation,
                                         request.get('text'), request.get('html'), request.get('include_html', False),
                                         generation=generation, buffered=self.server.clipboard_image)
                if operation == 'receive':
                    data = json.dumps(result, ensure_ascii=False).encode()

            authorize(force=True)
            self.server.activity(connection)
            if operation == 'send':
                return self.json_response(200, {}, close=True)
            self.send_response(200)
            self.send_header('Content-Type', 'image/png' if image else 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Connection', 'close')
            started = True
            self.end_headers()
            view = memoryview(data)
            for offset in range(0, len(view), 65536):
                authorize()
                self.wfile.write(view[offset:offset+65536])
        except OwnerError as error:
            if not started:
                self.json_response(error.status, {'error': error.reason}, close=True)
        except TimeoutError:
            if not started:
                self.json_response(408, {'error': 'clipboard_read_expired'}, close=True)
        except OSError:
            if not started:
                try:
                    reason = 'clipboard_image_unavailable' if image else 'clipboard_unavailable'
                    self.json_response(503, {'error': reason}, close=True)
                except OSError:
                    pass
        finally:
            slots.release()

    def reveal_upload(self, connection, generation, name, authorize):
        expected = connection.uploads.get(check_name(name))
        if not self.server.reveal or not expected or expected[0] != generation:
            raise FileError('file_changed')
        if revision(self.server.files.inbox_entry(name)[1]) != expected[1]:
            raise FileError('file_reveal_failed')
        owner = self.server.input_owner
        choice = owner.begin_file_reveal(connection.lease, generation)
        deadline = time.monotonic_ns() + 5_000_000_000
        packet = json.dumps([name, expected[1], generation, deadline, choice]).encode()
        try:
            local, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with local:
                with peer:
                    authorize(force=True)
                    socket.send_fds(self.server.reveal, [packet], [peer.fileno()])
                # Closing this endpoint cancels a pending execution gate.
                while time.monotonic_ns() < deadline:
                    authorize()
                    if select.select([local], [], [], .05)[0]:
                        if local.recv(1) != b'1':
                            raise FileError('file_reveal_failed')
                        break
            # The execution gate is earlier than the first Wayland buffer.
            # Don't return keyboard focus to the previously active editor.
            while time.monotonic_ns() < deadline:
                authorize()
                focused = owner.file_reveal_focused(connection.lease, choice)
                if focused is True:
                    return
                if focused is None:
                    break
                connection.stop.wait(.05)
            raise FileError('file_reveal_failed')
        finally:
            try:
                owner.file_reveal_focused(connection.lease, choice, cancel=True)
            except OwnerError:
                pass

    def remember_upload(self, connection, generation, offer):
        pending = self.server.files.find_upload(offer)
        if not self.server.reveal or not pending or not pending.published_revision:
            return
        if len(connection.uploads) >= CAPABILITY['max_items'] and offer.name not in connection.uploads:
            connection.uploads.pop(next(iter(connection.uploads)))
        connection.uploads[offer.name] = (generation, pending.published_revision)

    def file_operation(self, browser_lease, data):
        owner = self.server.input_owner
        store = self.server.files
        try:
            connection = self.lease_connection(browser_lease)
        except OwnerError as error:
            return self.json_response(error.status, {'error': error.reason}, close=True)
        pause_upload = self.path == '/files/upload/progress' and data.get('pause') is True
        upload_control = self.path == '/files/upload/progress' and (data.get('live') is True or pause_upload)
        holds_slot = not upload_control
        if holds_slot and not store.lock.acquire(blocking=False):
            return self.json_response(409, {'error': 'files_busy'}, close=True)
        self.close_connection = True
        started = False
        try:
            lease = connection.lease
            generation = owner.transfer_generation(lease, 'files')
            if not upload_control:
                store.expire_pending_upload(generation)
            deadline = time.monotonic() + 90
            next_check = 0
            archive = self.path in FILE_ARCHIVES
            upload_paused = threading.Event() if self.path == '/files/upload/resume' else None
            self.connection.settimeout(2)

            def allow_transfer(size):
                nonlocal deadline
                deadline += size / TRANSFER_BUDGET_BYTES_PER_SECOND

            def authorize(force=False):
                nonlocal next_check
                if upload_paused is not None and upload_paused.is_set():
                    raise FileError('file_paused')
                now = time.monotonic()
                if now >= deadline:
                    raise FileError('file_timeout', 408)
                if connection.stop.is_set() or self.server.stopping.is_set() or not owner.pump_allowed(lease):
                    raise FileError('stale_connection')
                if (archive or self.path == '/files/reveal') and select.select([self.connection], [], [], 0)[0]:
                    raise FileError('stale_connection')
                if force or now >= next_check:
                    if owner.transfer_generation(lease, 'files') != generation:
                        raise FileError('stale_connection')
                    next_check = now + .05
                if connection.expired():
                    raise OwnerError('idle_timeout', 409)

            def finish(status, result):
                nonlocal holds_slot, started
                if self.path != '/files/upload/progress' or pause_upload:
                    self.server.activity(connection)
                # All store work is complete. A client may submit the next
                # request before this response writer returns. Live progress
                # and pause requests never own the active upload's slot.
                if holds_slot:
                    store.lock.release()
                    holds_slot = False
                started = True
                return self.json_response(status, result, close=True)

            if self.path == '/files/reveal':
                self.reveal_upload(connection, generation, data.get('name'), authorize)
                return finish(200, {})
            if self.path == '/files/list':
                result = store.list_outbox(data.get('query', ''), data.get('tracked'))
                authorize(force=True)
                result['lock_generation'] = generation
                return finish(200, result)
            if self.path == '/files/upload':
                name, size = self.file_upload_header()
                allow_transfer(size)
                store.upload(name, size, self.rfile.read1, authorize)
                return finish(201, {'name': name})
            if self.path == '/files/upload-directory':
                length = self.file_upload_length(MAX_BATCH_BYTES + MAX_DIRECTORY_MANIFEST_BYTES)
                size = self.file_manifest_length()
                if not 0 < size <= min(length, MAX_DIRECTORY_MANIFEST_BYTES):
                    raise FileError('file_request', 400)
                allow_transfer(length)
                manifest = read_directory_manifest(self.rfile.read1, size, authorize)
                name = store.upload_directory(manifest, length-size, self.rfile.read1, authorize)
                return finish(201, {'name':name})
            if self.path == '/files/upload/progress':
                offer = check_upload_offer(data.get('ticket'), data.get('name'), data.get('size'),
                                           data.get('manifest_bytes', 0), data.get('manifest_revision'))
                if pause_upload:
                    authorize(force=True)
                progress = (dict(offset=store.active_upload_offset(lease, generation, offer, pause=pause_upload))
                            if upload_control
                            else store.upload_progress(offer))
                authorize(force=True)
                if progress.get('complete'):
                    self.remember_upload(connection, generation, offer)
                return finish(200, progress)
            if self.path == '/files/upload/resume':
                manifest_bytes = self.file_manifest_length()
                maximum = MAX_BATCH_BYTES + manifest_bytes if manifest_bytes else MAX_FILE_BYTES
                name, length = self.file_upload_header(maximum)
                total = self.headers.get('X-Luma-Upload-Size', '')
                offset = self.headers.get('X-Luma-Upload-Offset', '')
                if not re.fullmatch(r'[0-9]{1,10}', total) or not re.fullmatch(r'[0-9]{1,10}', offset):
                    raise FileError('file_upload_offset', 400)
                offer = check_upload_offer(self.headers.get('X-Luma-Upload'), name, int(total), manifest_bytes,
                                           self.headers.get('X-Luma-Manifest-Revision'))
                allow_transfer(length)
                def stop_upload():
                    upload_paused.set()
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                progress = store.resume_upload(offer, int(offset), length, generation, self.rfile.read1, authorize,
                                               lease=lease, stop=stop_upload)
                if progress['complete']:
                    self.remember_upload(connection, generation, offer)
                return finish(201 if progress['complete'] else 202, progress)

            offset = data.get('offset', 0)
            if type(offset) is not int or offset < 0:
                raise FileError('file_offset', 400)
            if archive:
                content_type = 'application/zip'
                archive_revision = data.get('archive_revision')
                if (offset or archive_revision is not None) and (
                        not isinstance(archive_revision, str) or not re.fullmatch(r'[a-f0-9]{64}', archive_revision)):
                    raise FileError('archive_changed')
                if self.path == '/files/archive-directory':
                    folder, expected = check_offer(data)
                    name = folder+'.zip'
                    download = store.directory_archive(folder, expected, authorize)
                else:
                    name = 'Luma Outbox.zip'
                    download = store.archive(data.get('files'), authorize)
            else:
                name, expected = check_offer(data)
                content_type = 'application/octet-stream'
                download = store.download(name, expected)
            with download as (source, size):
                if offset and offset >= size:
                    raise FileError('file_offset', 400)
                if archive:
                    digest = hashlib.sha256()
                    for block in blocks(source, size, authorize):
                        digest.update(block)
                    revision = digest.hexdigest()
                    if archive_revision is not None and archive_revision != revision:
                        raise FileError('archive_changed')
                source.seek(offset)
                size -= offset
                authorize(force=True)
                allow_transfer(size)
                self.server.activity(connection)
                # Send the last block only after revalidating the file and lease.
                # A stopped response is rejected by fetch when shorter than Content-Length.
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(size))
                self.send_header('X-Luma-Download-Offset', str(offset))
                self.send_header('X-Luma-Lock-Generation', str(generation))
                if archive:
                    self.send_header('X-Luma-Archive-Revision', revision)
                self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(name, safe=''))
                self.send_header('Connection', 'close')
                started = True
                self.end_headers()
                remaining = size
                for block in blocks(source, size, authorize):
                    remaining -= len(block)
                    if not remaining:
                        if not archive:
                            store.check_download(source, expected)
                        authorize(force=True)
                    self.wfile.write(block)
        except (FileError, OwnerError, OSError) as error:
            if holds_slot and isinstance(error, OwnerError) and error.reason == 'files_locked':
                try:
                    store.discard_pending_upload()
                except OSError:
                    pass
            if not started:
                if isinstance(error, (FileError, OwnerError)):
                    status, reason = error.status, error.reason
                elif isinstance(error, TimeoutError):
                    status, reason = 408, 'file_timeout'
                else:
                    status, reason = 503, 'file_unavailable'
                try:
                    self.json_response(status, {'error': reason}, close=True)
                except OSError:
                    pass
        finally:
            if holds_slot:
                store.lock.release()

    def file_manifest_length(self):
        encoded = self.headers.get('X-Luma-Manifest-Bytes', '0')
        if not re.fullmatch(r'[0-9]{1,6}', encoded):
            raise FileError('file_request', 400)
        return int(encoded)

    def file_upload_header(self, maximum=MAX_FILE_BYTES):
        encoded = self.headers.get('X-Luma-Name', '')
        if not encoded.isascii() or len(encoded) > MAX_NAME_BYTES * 3:
            raise FileError('file_name', 400)
        try:
            name = check_name(unquote(encoded, errors='strict'))
        except UnicodeError:
            raise FileError('file_name', 400) from None
        return name, self.file_upload_length(maximum)

    def file_upload_length(self, maximum):
        length = self.headers.get('Content-Length', '')
        if (self.headers.get('Transfer-Encoding') or self.headers.get('Content-Encoding')
                or self.headers.get('Content-Type') != 'application/octet-stream'
                or not re.fullmatch(r'[0-9]{1,10}', length)):
            raise FileError('file_request', 400)
        size = int(length)
        if size > maximum:
            raise FileError('file_size', 413)
        return size

    def stream_audio(self, browser_lease, profile, playback, replace):
        owner = self.server.input_owner
        try:
            connection = self.lease_connection(browser_lease)
        except OwnerError as error:
            return self.json_response(error.status, {'error': error.reason}, close=True)
        if not isinstance(profile, str) or profile not in AUDIO_PROFILES:
            return self.json_response(400, {'error': 'audio_profile'}, close=True)
        if (playback is not None and (not isinstance(playback, str)
                or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', playback))
                or type(replace) is not bool or replace and (profile != 'voice' or playback is None)):
            return self.json_response(400, {'error': 'audio_handoff'}, close=True)
        stream = AudioStream(connection, profile, playback)
        try:
            generation = owner.transfer_generation(connection.lease, 'audio')
            self.server.begin_audio(stream, replace)
        except OwnerError as error:
            return self.json_response(error.status, {'error': error.reason}, close=True)
        started = False
        self.close_connection = True
        peer = self.connection

        def active():
            return (not connection.stop.is_set() and not self.server.stopping.is_set()
                    and not stream.retire.is_set() and owner.pump_allowed(connection.lease))

        try:
            if not active() or owner.transfer_generation(connection.lease, 'audio') != generation:
                return self.json_response(409, {'error': 'stale_connection'}, close=True)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            peer.settimeout(.2)
            audio_format = AUDIO_PROFILES[profile]
            frame_bytes = audio_format['frame_samples'] * audio_format['channels'] * 2
            with self.server.audio.capture(profile) as capture:
                while (frame := read_frame(capture, peer, active, frame_bytes)) is not None:
                    if owner.transfer_generation(connection.lease, 'audio') != generation or not active():
                        break
                    if not started:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/octet-stream')
                        self.send_header('Connection', 'close')
                        started = True
                        self.end_headers()
                    self.wfile.write(frame)
            if not started:
                self.json_response(409, {'error': 'stale_connection'}, close=True)
        except OwnerError as error:
            if not started:
                self.json_response(error.status, {'error': error.reason}, close=True)
        except AudioUnavailable as error:
            self.server.record_event('audio_unavailable', reason=str(error), streaming=started)
            if not started:
                self.json_response(503, {'error': 'audio_unavailable'}, close=True)
        except OSError as error:
            self.server.record_event('audio_io_closed', errno=error.errno, streaming=started)
            if not started:
                try:
                    self.json_response(503, {'error': 'audio_unavailable'}, close=True)
                except OSError:
                    pass
        finally:
            self.server.finish_audio()

    def translate_path(self, path):
        path = unquote(urlsplit(path).path)
        # Ship only Luma's built-in artwork, never the user's current wallpaper.
        if path == LOGIN_WALLPAPER:
            return str(ROOT / 'ui/wallpapers/blue-hour.jpg')
        if path.startswith('/novnc/'):
            base = ROOT / '.local/remote/usr/share/novnc'
            relative = path[len('/novnc/'):]
        else:
            base = ROOT / 'remote'
            relative = 'index.html' if path == '/' else path.lstrip('/')
        target = (base / relative).resolve()
        if not target.is_relative_to(base.resolve()):
            return str(base / '__not_found__')
        return str(target)

    def list_directory(self, _path):
        self.send_error(404)

    def do_HEAD(self):
        self.send_error(405)

    def new_websocket_client(self):
        if self.microphone_connection:
            return self.receive_microphone(self.connection_context)
        connection = self.connection_context
        target = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_socket = self.request.socket
        owner = self.server.input_owner
        lease = None
        retirement_started = False
        stats = {'reason': 'client_disconnect'}

        def begin_retire():
            # A delegated connection also reserves a return to its supervisor
            # on loss of transport. Never take this hint from the HTTP client.
            with self.server.state_lock:
                room = self.server.room
                handoff = not connection.expired() and (room.handoff is not None or room.delegated)
            owner.begin_retire(lease, stats['reason'], handoff=handoff)

        delivery = DeliveryTrace() if os.getenv('LUMA_TRACE_DELIVERY') == 'segments' else None
        try:
            with self.server.state_lock:
                connection.socket = raw_socket
            if not connection.stop.is_set() and not self.server.stopping.is_set():
                # The legacy X11 barrier must precede its exporter connection.
                # A rebound Headless source only grants control after the new
                # capture process has received a complete protected frame.
                if not connection.capture_frame_required:
                    lease = owner.acquire(connection.browser_lease)
                    with self.server.state_lock:
                        connection.lease = lease
                target.settimeout(1)
                target.connect(self.server.unix_target)
                owner.verify_target(target)
                control_input = owner.delivery == 'control'
                # RFB starts with the server version. Closing the Unix stream
                # before x11vnc sends it can abort protocol detection before
                # the exporter registers the client that emits our terminal.
                # A browser timeout or cancellation retires input immediately,
                # but keeps this one target open until the exporter can finish.
                # Watch the TCP close without consuming any WebSocket bytes.
                poller = select.poll()
                poller.register(target, select.POLLIN)
                poller.register(raw_socket, select.POLLRDHUP)
                frame_deadline = time.monotonic() + 5
                while not self.server.stopping.is_set():
                    if connection.stop.is_set() and not retirement_started:
                        if lease is None:
                            break
                        begin_retire()
                        retirement_started = True
                        if control_input:
                            break
                        poller.unregister(raw_socket)
                    if lease is None and time.monotonic() >= frame_deadline:
                        stats = {'reason': 'capture_frame_timeout'}
                        break
                    ready = {fd for fd, _ in poller.poll(100)}
                    if raw_socket.fileno() in ready and not connection.stop.is_set():
                        stats = {'reason': 'peer_closed'}
                        connection.stop.set()
                        continue
                    if target.fileno() not in ready:
                        continue
                    if target.recv(1, socket.MSG_PEEK):
                        if not connection.stop.is_set():
                            if lease is None:
                                # The private adapter creates the RFB client only
                                # after accepting F. Core consumes that one frame
                                # grant and rechecks the current lock generation.
                                lease = owner.acquire(connection.browser_lease)
                                with self.server.state_lock:
                                    if connection.stop.is_set() or self.server.stopping.is_set():
                                        break
                                    connection.lease = lease
                            raw_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                            with owner.pump_events() as idle_wake:
                                stats = proxy(self.request, target, lambda: connection.stop.is_set() or
                                              self.server.stopping.is_set() or not owner.pump_allowed(lease) or
                                              connection.expired(),
                                              activity=(lambda: self.server.activity(connection)) if connection.idle else None,
                                              receipts=connection.receipts, interactive=connection.interactive,
                                              microphone_active=connection.microphone_active.is_set,
                                              image_cache=connection.image_cache, delivery=delivery, idle_wake=idle_wake,
                                              image_cache_pixel=connection.image_cache_pixel,
                                              binary_probe_reply=connection.binary_probe_reply,
                                              capture_input=(lambda events: owner.seat_input(lease, events))
                                              if control_input else None)
                    else:
                        stats = {'reason': 'target_closed'}
                    break
        except OwnerError as error:
            stats = {'reason': error.reason}
        except OSError:
            stats = {'reason': 'target_connect_error'}
        finally:
            connection.stop.set()
            if connection.expired():
                stats['reason'] = 'idle_timeout'
            elif stats['reason'] == 'idle_timeout':
                # Revocation can also stop a batch before it reaches the seat.
                stats['reason'] = 'client_disconnect'
            details = {key: stats[key] for key in ('peer_close', 'input_timeout_phase', 'input_queue',
                                                   'queued_output_bytes', 'queued_output_chunks') if key in stats}
            self.server.record_event('pump_stopped', browser_lease=connection.browser_lease,
                                     reason=stats['reason'], **details)
            try:
                if lease is not None:
                    try:
                        if not retirement_started:
                            begin_retire()
                        stats['retire_acknowledged'] = True
                    except OwnerError as error:
                        # An unavailable controller never certifies a normal drain.
                        # Closing its owner connection leaves the core fenced from
                        # future grants until the actual old terminal is observed.
                        owner.fail(error.reason)
                        stats.update(retire_acknowledged=False, retire_error=error.reason)
                target.close()
                if lease is not None:
                    stats['input'] = owner.target_closed(lease)
                # Do not attempt a blocking WebSocket close handshake on a peer
                # that may have vanished. No old queues survive this connection.
                try:
                    raw_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                raw_socket.close()
                with self.server.state_lock:
                    connection.socket = None
            finally:
                # The stop flag already invalidates media. Reap its process
                # after the compositor has quarantined the old input lease.
                stop_video(self.server, connection)
        if delivery is not None:
            # Publish only in the session directory, after input retirement.
            # The browser-facing transport status stays small.
            try:
                temporary = self.server.run / 'remote-delivery.json.tmp'
                temporary.write_text(json.dumps(dict(events=delivery.events, seat=delivery.seat,
                                                     unconfirmed=delivery.unconfirmed, truncated=delivery.truncated)))
                temporary.replace(self.server.run / 'remote-delivery.json')
            except OSError:
                stats['delivery_trace_error'] = True
        with self.server.state_lock:
            self.server.last_transport = stats
        temporary = self.server.run / 'remote-transport.json.tmp'
        temporary.write_text(json.dumps(stats, indent=2) + '\n')
        temporary.replace(self.server.run / 'remote-transport.json')

    def receive_microphone(self, connection):
        owner = self.server.input_owner
        ws = self.request
        ws.settimeout(.15)
        ws.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
        ws.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        reason = 'microphone_closed'
        frames = dropped = 0
        rows = [] if os.getenv('LUMA_TRACE_DELIVERY') == 'segments' else None
        if rows is not None:
            started_us = time.monotonic_ns() // 1000
            authorization_us = []
        try:
            generation = owner.transfer_generation(connection.lease, 'audio')
            with self.server.microphone.microphone() as process:
                fd = process.stdin.fileno()
                fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, MICROPHONE_FRAME_BYTES)
                os.set_blocking(fd, False)
                connection.microphone_active.set()
                owner.wake_pump()
                ws.sendmsg(b'\x01')
                last_frame = next_frame = time.monotonic()
                frame_seconds = MICROPHONE_FORMAT['frame_samples'] / MICROPHONE_FORMAT['rate']
                burst = MICROPHONE_FORMAT['window_frames'] * frame_seconds
                while (not connection.stop.is_set() and not self.server.stopping.is_set()
                       and owner.pump_allowed(connection.lease)):
                    if process.poll() is not None:
                        raise AudioUnavailable('microphone_player_exited')
                    now = time.monotonic()
                    if now - last_frame >= 1.5:
                        raise Expired('microphone_idle')
                    if not ws.pending() and not select.select((ws,), (), (), .1)[0]:
                        if owner.transfer_generation(connection.lease, 'audio') != generation:
                            raise Expired('microphone_locked')
                        continue
                    try:
                        frame = ws.recvmsg()
                    except WebSocketWantReadError:
                        while ws.pongs:
                            ws.pong(ws.pongs.popleft())
                        if ws.health_replies:
                            raise Expired('microphone_format')
                        continue
                    if frame is None:
                        break
                    if len(frame) != MICROPHONE_FRAME_BYTES or ws.health_replies:
                        raise Expired('microphone_format')
                    trace_frame = rows is not None and frames < MICROPHONE_TRACE_LIMIT
                    timing = [] if trace_frame else None
                    if trace_frame:
                        received_us = time.monotonic_ns() // 1000
                    if owner.transfer_generation(connection.lease, 'audio', timing) != generation:
                        raise Expired('microphone_locked')
                    if connection.stop.is_set() or self.server.stopping.is_set():
                        break
                    last_frame = time.monotonic()
                    next_frame = max(last_frame, next_frame) + .95*frame_seconds
                    if next_frame > last_frame + burst:
                        raise Expired('microphone_rate')
                    frames += 1
                    if trace_frame:
                        row = [received_us, int(last_frame * 1_000_000), None, None, None]
                        rows.append(row)
                        # Parallel to rows, after acquiring the owner lock and after control sendall.
                        authorization_us.append(timing)
                        previous_drops = dropped
                    try:
                        # One 40 ms frame fits atomically. Skip it if PulseAudio
                        # is stalled instead of backlogging older speech.
                        os.write(fd, frame)
                    except BlockingIOError:
                        dropped += 1
                    if trace_frame:
                        row[2] = time.monotonic_ns() // 1000
                        row[3] = dropped != previous_drops
                    ws.sendmsg(b'\x01')
                    if trace_frame:
                        row[4] = time.monotonic_ns() // 1000
        except OwnerError as error:
            reason = 'microphone_locked' if error.reason == 'audio_locked' else 'microphone_closed'
        except Expired as error:
            reason = str(error)
        except (AudioUnavailable, OSError, WebSocketWantWriteError):
            reason = 'microphone_unavailable'
        finally:
            connection.microphone_active.clear()
            owner.wake_pump()
        if rows is not None:
            self.microphone_delivery = dict(
                started_us=started_us, finished_us=time.monotonic_ns() // 1000,
                frames=frames, dropped=dropped, reason=reason, truncated=frames > len(rows),
                fields=['received_us', 'authorized_us', 'pipe_us', 'dropped', 'ack_us'], rows=rows,
                authorization_us=authorization_us)
        self.server.record_event('microphone_stopped', reason=reason, frames=frames, dropped=dropped)
        if ws.socket is None:
            return
        try:
            if reason == 'microphone_locked':
                ws.close_gracefully(4001, reason, MICROPHONE_LOCK_CLOSE_GRACE)
            else:
                ws.close(4001, reason)
        except (OSError, WebSocketWantWriteError):
            pass

    def handle_upgrade(self):
        url = urlsplit(self.path)
        self.microphone_connection = url.path == '/microphone'
        login = self.current_login()
        if url.path not in ('/websocket', '/microphone') or not self.allowed_origin() or not login:
            return self.send_error(403)
        params = parse_qs(url.query)
        lease = params.get('lease', [''])[0]
        if not re.fullmatch(r'[0-9a-f-]{36}', lease):
            return self.send_error(400)
        if self.microphone_connection:
            if self.server.microphone is None:
                return self.send_error(403)
            if not self.server.microphone_lock.acquire(blocking=False):
                return self.send_error(409)
            self.microphone_delivery = None
            try:
                try:
                    self.connection_context = self.lease_connection(lease)
                except OwnerError as error:
                    return self.json_response(error.status, {'error': error.reason}, close=True)
                return super().handle_upgrade()
            finally:
                self.server.microphone_lock.release()
                if self.microphone_delivery is not None:
                    save_microphone_delivery(self.server.run, self.microphone_delivery)
        if not self.server.connection_lock.acquire(blocking=False):
            return self.send_error(409)
        connection = None
        try:
            readiness = self.server.input_owner.refresh()
            if self.server.stopping.is_set() or not readiness['input_ready'] or readiness['input_state'] != 'fenced':
                return self.json_response(409 if readiness['input_state'] in ('active', 'draining', 'fenced') else 503,
                                          {'error': 'input_unavailable', **readiness})
            images = params.get('images')
            pixel_mode = pixel_cache_mode(url.query)
            viewer = params.get('viewer', [''])[0]
            if viewer and not re.fullmatch(r'[0-9a-f]{32}', viewer):
                return self.send_error(400)
            viewer = browser_viewer(login, viewer)
            connection = Connection(lease, viewer=viewer, login=login, idle=self.server.idle,
                                    receipts=params.get('receipt') == ['1'],
                                    image_cache=int(images[0]) if images in (['1'], ['2'], ['3']) else 0,
                                    image_cache_pixel=pixel_mode,
                                    binary_probe_reply=wants_binary_probe_reply(url.query),
                                    capture_frame_required=readiness['remote_input'].get('capture_frame_required') is True,
                                    interactive=params.get('interactive') == ['1'])
            self.connection_context = connection
            resume = params.get('resume', [None])[0]
            lock = None
            if resume is not None:
                if not re.fullmatch(r'[0-9a-f]{32}', resume):
                    return self.send_error(400)
                try:
                    lock = self.server.input_owner.unlocked_generation()
                except OwnerError:
                    return self.send_error(409)
            with self.server.state_lock:
                # Logout can race a slow readiness or lock check. Admission and
                # the logout scan share state_lock, so neither can miss the other.
                reserved = not self.server.logins.active(login) or not self.server.room.may_join(
                    viewer, resume, lock, lock_pending=readiness['remote_input'].get('lock_pending'))
                if not reserved and connection.idle:
                    recovery = params.get('recovery', [None])[0]
                    reserved = not connection.idle.start(lease, viewer, recovery)
                if not reserved:
                    self.server.room.joined(viewer)
                    self.server.connection = connection
            if reserved:
                return self.send_error(409)
            super().handle_upgrade()
        finally:
            if connection is not None:
                with self.server.state_lock:
                    if self.server.connection is connection:
                        self.server.connection = None
                        self.server.room.closed(timed_out=connection.expired(), granted=connection.lease is not None)
                        self.server.attention(self.server.room.assistance)
                connection.done.set()
            self.server.connection_lock.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--socket', required=True)
    parser.add_argument('--source-epoch', required=True)
    parser.add_argument('--exporter-pid', type=int, required=True)
    parser.add_argument('--exporter-start-ticks', required=True)
    parser.add_argument('--view-only-capture', action='store_true')
    parser.add_argument('--low-bandwidth', action='store_true')
    parser.add_argument('--interactive-preview', action='store_true')
    parser.add_argument('--listen-port', type=int, default=0)
    parser.add_argument('--password-file', type=Path)
    parser.add_argument('--https-origin', type=https_origin)
    parser.add_argument('--follow-window', action='store_true')
    parser.add_argument('--ime', action='store_true')
    add_transfer_options(parser)
    parser.add_argument('--audio', action='store_true')
    parser.add_argument('--microphone', action='store_true')
    parser.add_argument('--reveal-fd', type=int)
    parser.add_argument('--agent-browser-fd', type=int)
    parser.add_argument('--video-address')
    parser.add_argument('--video-client-address')
    parser.add_argument('--video-turn-config', type=Path)
    parser.add_argument('--video-window', type=int)
    parser.add_argument('--video-runtime', type=Path)
    add_idle_options(parser, gateway=True)
    args = parser.parse_args()
    timeout, warning = idle_seconds(parser, args, gateway=True)
    if not 0 <= args.listen_port <= 65535:
        parser.error('--listen-port must be between 0 and 65535')
    if not re.fullmatch(r'[0-9a-fA-F]{32}', args.source_epoch) or args.exporter_pid <= 0 or not re.fullmatch(r'[0-9]+', args.exporter_start_ticks):
        parser.error('Invalid remote source or exporter process identity')
    video_arguments = (args.video_address, args.video_window, args.video_runtime)
    if any(value is not None for value in (*video_arguments, args.video_client_address, args.video_turn_config)) and (
            not all(video_arguments) or args.video_window <= 0):
        parser.error('Remote video requires an ICE address, host window and media runtime')
    turn = None
    if args.video_turn_config is not None:
        if args.video_client_address is not None:
            parser.error('TURN video cannot also set a direct client address')
        try:
            turn = TurnRelay(args.video_turn_config)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    try:
        server = GatewayServer(RequestHandlerClass=Handler, listen_host='127.0.0.1', listen_port=args.listen_port,
                               web=str(ROOT / 'remote'), unix_target=args.socket)
    except OSError as error:
        parser.exit(1, f'Cannot listen on 127.0.0.1:{args.listen_port}: {error}\n')
    server.daemon_threads = True
    try:
        server.password_login = PasswordLogin(args.password_file) if args.password_file else None
    except (ValueError, OSError):
        server.server_close()
        parser.exit(1, 'Invalid private password record\n')
    secret = os.environ.get('LUMA_REMOTE_RECONNECT_TOKEN')
    if secret is not None and not re.fullmatch(r'[A-Za-z0-9_-]{43}', secret):
        parser.exit(1, 'Invalid reconnect token\n')
    server.secret = secret or secrets.token_urlsafe(32)
    server.logins = BrowserLogins(args.run, server.secret)
    server.cookie_name = 'luma_session_' + str(server.server_address[1])
    server.https_origin = args.https_origin
    server.https_host = args.https_origin.removeprefix('https://') if args.https_origin else None
    server.connection_lock = threading.Lock()
    server.state_lock = threading.Lock()
    server.connection = None
    server.room = Collaboration()
    server.idle = IdlePolicy(timeout, warning) if timeout else None
    server.attention = Attention(args.run)
    server.browser = BrowserBridge(args.agent_browser_fd) if args.agent_browser_fd is not None else None
    server.stopping = threading.Event()
    server.last_transport = None
    server.run = args.run
    server.runtime = os.environ['XDG_RUNTIME_DIR']
    server.follow_window = args.follow_window
    server.interactive_preview = args.interactive_preview and args.view_only_capture
    server.ime = args.ime
    server.transfers = grants = TransferPermissions.from_args(args)
    server.clipboard_image = grants.clipboard and (Path(server.runtime) / 'clipboard-png.sock').is_socket()
    server.clipboard_image_lock = threading.Lock()
    server.clipboard_text_slots = threading.BoundedSemaphore(2)
    server.audio = AudioRuntime(server.runtime) if args.audio else None
    server.audio_condition = threading.Condition()
    server.audio_stream = None
    server.audio_replacing = False
    server.microphone = AudioRuntime(server.runtime) if args.microphone else None
    server.microphone_lock = threading.Lock()
    server.files = FileTransfer(args.run / 'remote-files') if grants.files else None
    server.reveal = socket.socket(fileno=args.reveal_fd) if args.reveal_fd is not None else None
    if server.reveal:
        server.reveal.setblocking(False)
    if server.files:
        try:
            server.files.cleanup_staging()
        except OSError:
            print('Remote file staging unavailable', file=sys.stderr, flush=True)
            server.files = None
    record_lock = threading.Lock()
    def record(name, **values):
        entry = dict(values)
        entry.update(event=name, monotonic_ns=time.monotonic_ns(), gateway_pid=os.getpid(),
                     source_epoch=args.source_epoch)
        try:
            with record_lock:
                if name == 'source_fault':
                    fault = dict(source_epoch=args.source_epoch, exporter_pid=args.exporter_pid,
                                 exporter_start_ticks=args.exporter_start_ticks, gateway_pid=os.getpid(),
                                 reason=values['reason'])
                    temporary = args.run / f'remote-source-fault.{os.getpid()}.tmp'
                    temporary.write_text(json.dumps(fault) + '\n')
                    temporary.replace(args.run / 'remote-source-fault.json')
                with (args.run / 'remote-input.jsonl').open('a') as stream:
                    stream.write(json.dumps(entry, separators=(',', ':')) + '\n')
        except OSError:
            # Diagnostics must never interrupt the ordered socket cleanup.
            print('Remote input diagnostic write failed', file=sys.stderr, flush=True)
    # websockify reserves `record` for traffic recording. Keep diagnostics on a
    # distinct attribute so opening a connection never enables that facility.
    server.record_event = record
    server.input_owner = InputOwner(server.runtime, args.source_epoch, args.exporter_pid,
                                    args.exporter_start_ticks, record,
                                    delivery='control' if args.view_only_capture else 'host')
    server.video = (RemoteVideo(ROOT, args.video_runtime, args.run / 'remote-video-registry.bin',
                                args.video_address, args.video_client_address, turn, os.environ['DISPLAY'], args.video_window,
                                server.input_owner, server.stopping, record)
                    if args.video_address else None)
    if (args.run / 'remote-source-fault.json').exists():
        server.input_owner.fail('source_fault_recorded')
    base_url = 'http://127.0.0.1:' + str(server.server_address[1])
    link = args.run / 'remote-url'
    query = f'?lite=1&hd={int(not args.low_bandwidth)}' if args.interactive_preview else ''
    link.write_text(base_url + '/' + query + '#token=' + server.secret + '\n')
    link.chmod(0o600)
    metadata = {'url': base_url + '/', 'port': server.server_address[1], 'pid': os.getpid(), 'collaboration': True,
                'window_intents': True, 'assistance': True,
                'url_file': str(link), 'transport': 'lossless RFB over authenticated loopback WebSocket',
                'source_epoch': args.source_epoch, 'exporter_pid': args.exporter_pid,
                'exporter_start_ticks': args.exporter_start_ticks,
                **server.input_owner.status()}
    if server.idle:
        metadata['idle'] = dict(timeout=timeout, warning=warning)
    if server.password_login:
        metadata['password_url'] = base_url + '/' + query
    if args.https_origin:
        metadata['https_origin'] = args.https_origin
    from session_memory import release_startup_heap
    release_startup_heap()
    temporary = args.run / 'remote.json.tmp'
    temporary.write_text(json.dumps(metadata, indent=2) + '\n')
    temporary.replace(args.run / 'remote.json')

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=.1)
    except KeyboardInterrupt:
        pass
    except PasswordChanged:
        record('gateway_password_changed')
    except ControlConnectionLost:
        record('gateway_control_lost')
        sys.exit(os.EX_TEMPFAIL)
    finally:
        server.stopping.set()
        server.input_owner.wake_pump()
        # Stop accepting TCP connections before waiting on lease and media cleanup.
        server.server_close()
        if server.reveal:
            server.reveal.close()
        link.unlink(missing_ok=True)
        with server.state_lock:
            connection = server.connection
        if connection is not None:
            try:
                stop_connection(server, connection)
            except OwnerError:
                pass
            connection.done.wait(2.5)
        server.input_owner.close()
        if connection is not None:
            connection.done.wait(.25)


if __name__ == '__main__':
    main()
