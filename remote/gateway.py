#!/usr/bin/env python3
"""Loopback-only authenticated access to one private Luma output."""
import argparse
import hmac
from http.cookies import CookieError, SimpleCookie
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sys
import threading
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if not (ROOT / '.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py').is_file():
    raise SystemExit('Run scripts/bootstrap-remote.sh before starting the remote gateway')
sys.path.insert(0, str(ROOT / '.local/remote/usr/lib/python3/dist-packages'))
sys.path.insert(0, str(ROOT / 'scripts'))
from websockify.websocketproxy import LibProxyServer, ProxyRequestHandler
from input_state import release_input
from transport import BoundedWebSocket, BROWSER_LIMITS, LIMITS, proxy
from control_client import ControlClient


class Handler(ProxyRequestHandler):
    SocketClass = BoundedWebSocket
    timeout = 5

    def log_message(self, _format, *_args):
        # Never put URLs, cookies, tokens or desktop input into logs.
        pass

    def allowed_origin(self):
        host = self.headers.get('Host', '')
        try:
            local = urlsplit('http://' + host).hostname in ('127.0.0.1', 'localhost', '::1')
        except ValueError:
            return False
        return local and self.headers.get('Origin') == 'http://' + host

    def authenticated(self):
        try:
            cookies = SimpleCookie(self.headers.get('Cookie', ''))
            value = cookies[self.server.cookie_name].value
            return value.isascii() and hmac.compare_digest(value, self.server.secret)
        except (KeyError, ValueError, CookieError):
            return False

    def json_response(self, code, value, cookie=None):
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; connect-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        super().end_headers()

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path == '/output':
            lease = parse_qs(url.query).get('lease', [''])[0]
            with self.server.state_lock:
                if not self.authenticated() or not lease or lease != self.server.lease:
                    return self.json_response(409, {'error': 'stale_connection'})
                try:
                    with ControlClient(self.server.runtime) as control:
                        output = control.state()['state']['outputs'][0]
                except (OSError, RuntimeError, IndexError):
                    return self.json_response(503, {'error': 'output_unavailable'})
            return self.json_response(200, {'output': output, 'scales': [1, 1.25, 1.5, 2]})
        if path == '/session':
            authenticated = self.authenticated()
            with self.server.state_lock:
                state = {'authenticated': authenticated, 'busy': bool(self.server.lease),
                         'ime': self.server.ime}
                if authenticated:
                    state['transport'] = {'limits': LIMITS, 'browser': BROWSER_LIMITS,
                                          'last': self.server.last_transport}
            return self.json_response(200 if authenticated else 401, state)
        if path not in ('/', '/viewer.js', '/connection-health.js', '/style.css') and not path.startswith('/novnc/'):
            return self.send_error(404)
        super().do_GET()

    def do_POST(self):
        if not self.allowed_origin():
            return self.json_response(403, {'error': 'origin'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 2048:
                return self.json_response(413, {'error': 'size'})
            data = json.loads(self.rfile.read(size))
        except (ValueError, json.JSONDecodeError):
            return self.json_response(400, {'error': 'request'})
        if not isinstance(data, dict):
            return self.json_response(400, {'error': 'request'})
        if self.path == '/session':
            token = data.get('token', '')
            if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(token, self.server.secret):
                return self.json_response(403, {'error': 'authentication'})
            return self.json_response(200, {'authenticated': True},
                self.server.cookie_name + '=' + self.server.secret + '; HttpOnly; SameSite=Strict; Path=/')
        if self.path == '/release' and self.authenticated():
            with self.server.state_lock:
                if data.get('lease') != self.server.lease or not self.server.lease:
                    return self.json_response(409, {'error': 'stale_connection'})
                ok = release_input()
            return self.json_response(200 if ok else 503, {'released': ok})
        if self.path == '/disconnect' and self.authenticated():
            with self.server.state_lock:
                if data.get('lease') != self.server.lease or not self.server.lease:
                    return self.json_response(409, {'error': 'stale_connection'})
                self.server.cancelled_lease = self.server.lease
                if self.server.active_socket is not None:
                    try:
                        self.server.active_socket.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            # The connection owner discards its queues and releases input
            # before releasing the exclusive lease. release_input() first
            # waits for core cancellation; this is not a downstream drain of
            # bytes already accepted by the exporter or its X connection.
            return self.json_response(202, {'disconnecting': True})
        if self.path == '/output' and self.authenticated():
            with self.server.state_lock:
                if data.get('lease') != self.server.lease or not self.server.lease:
                    return self.json_response(409, {'error': 'stale_connection'})
                sequence = data.get('sequence')
                if type(sequence) is not int or not 0 < sequence < 2**53:
                    return self.json_response(400, {'error': 'sequence'})
                if sequence <= self.server.output_sequence:
                    return self.json_response(409, {'error': 'stale_configuration'})
                try:
                    with ControlClient(self.server.runtime) as control:
                        reply = control.request('configure_output', width=data.get('width'),
                                                height=data.get('height'), scale=data.get('scale'))
                except (OSError, RuntimeError):
                    return self.json_response(503, {'error': 'output_unavailable'})
                if reply['status'] != 'accepted':
                    return self.json_response(400, {'error': 'unsupported_output_configuration'})
                self.server.output_sequence = sequence
            return self.json_response(202, {'configuration_id': reply['configuration_id']})
        self.json_response(403, {'error': 'authentication'})

    def translate_path(self, path):
        path = unquote(urlsplit(path).path)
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
        target = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_socket = self.request.socket
        try:
            with self.server.state_lock:
                self.server.active_socket = raw_socket
                cancelled = self.server.cancelled_lease == self.server.lease
            if cancelled:
                stats = {'reason': 'client_disconnect'}
            else:
                target.settimeout(1)
                target.connect(self.server.unix_target)
                raw_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                stats = proxy(self.request, target)
        except OSError:
            stats = {'reason': 'target_connect_error'}
        finally:
            target.close()
            # Do not attempt a blocking WebSocket close handshake on a peer
            # that may have vanished. No old queues survive this connection.
            try:
                raw_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            raw_socket.close()
        with self.server.state_lock:
            self.server.last_transport = stats
        temporary = self.server.run / 'remote-transport.json.tmp'
        temporary.write_text(json.dumps(stats, indent=2) + '\n')
        temporary.replace(self.server.run / 'remote-transport.json')

    def handle_upgrade(self):
        url = urlsplit(self.path)
        if url.path != '/websocket' or not self.allowed_origin() or not self.authenticated():
            return self.send_error(403)
        params = parse_qs(url.query)
        lease = params.get('lease', [''])[0]
        if not re.fullmatch(r'[0-9a-f-]{36}', lease):
            return self.send_error(400)
        if not self.server.connection_lock.acquire(blocking=False):
            return self.send_error(409)
        try:
            with self.server.state_lock:
                self.server.lease = lease
                self.server.cancelled_lease = None
                self.server.output_sequence = 0
            super().handle_upgrade()
        finally:
            with self.server.state_lock:
                release_input()
                self.server.active_socket = None
                self.server.lease = None
            self.server.connection_lock.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--socket', required=True)
    parser.add_argument('--ime', action='store_true')
    args = parser.parse_args()
    server = LibProxyServer(RequestHandlerClass=Handler, listen_host='127.0.0.1', listen_port=0,
                            web=str(ROOT / 'remote'), unix_target=args.socket)
    server.daemon_threads = True
    server.secret = secrets.token_urlsafe(32)
    server.cookie_name = 'luma_session_' + str(server.server_address[1])
    server.connection_lock = threading.Lock()
    server.state_lock = threading.Lock()
    server.lease = None
    server.cancelled_lease = None
    server.active_socket = None
    server.last_transport = None
    server.run = args.run
    server.runtime = os.environ['XDG_RUNTIME_DIR']
    server.output_sequence = 0
    server.ime = args.ime
    if not release_input():
        raise RuntimeError('Cannot reset private display input')
    base_url = 'http://127.0.0.1:' + str(server.server_address[1])
    link = args.run / 'remote-url'
    link.write_text(base_url + '/#token=' + server.secret + '\n')
    link.chmod(0o600)
    metadata = {'url': base_url + '/', 'port': server.server_address[1], 'pid': os.getpid(),
                'url_file': str(link), 'transport': 'lossless RFB over authenticated loopback WebSocket'}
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
    finally:
        link.unlink(missing_ok=True)
        release_input()
        server.server_close()


if __name__ == '__main__':
    main()
