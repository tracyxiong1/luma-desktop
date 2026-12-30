"""Loopback entry point. Opening a desktop always joins the regular passive viewer."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import tempfile

from collaboration_wait import Unavailable


ASSETS = Path(__file__).resolve().parents[1]/'remote/dashboard'
CONTENT = {'/': ('index.html', 'text/html'), '/dashboard.js': ('dashboard.js', 'text/javascript'),
           '/dashboard.css': ('dashboard.css', 'text/css')}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def reply(self, status, data=None, mime='application/json'):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                         "script-src 'self'; style-src 'self'; connect-src 'self'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get('Host') != self.server.host or self.path not in CONTENT:
            return self.reply(404)
        name, mime = CONTENT[self.path]
        self.reply(200, (ASSETS/name).read_bytes(), mime)

    def do_POST(self):
        auth = self.headers.get('Authorization', '')
        if (self.headers.get('Host') != self.server.host or self.headers.get('Origin') != 'http://' + self.server.host
                or not auth.isascii() or not secrets.compare_digest(auth, 'Bearer ' + self.server.token)):
            return self.reply(403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get('Transfer-Encoding') or not 0 < size <= 256:
                return self.reply(400)
            request = json.loads(self.rfile.read(size))
            if self.path == '/list' and request == {}:
                return self.reply(200, [{k: v for k, v in row.items() if k != 'directory'}
                                        for row in self.server.listing()])
            if (self.path == '/open' and isinstance(request, dict) and set(request) == {'name', 'generation'}
                    and all(isinstance(v, str) and v for v in request.values())):
                entry = self.server.resolve(request['name'], request['generation'])
                url, fragment = entry.split('#')
                return self.reply(200, dict(url=url + ('&' if '?' in url else '?') + 'join=1#' + fragment))
        except (ValueError, Unavailable, OSError, TypeError, KeyError):
            return self.reply(409)
        self.reply(400)


def create(listing, resolve):
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.host = '127.0.0.1:' + str(server.server_port)
    server.token = secrets.token_urlsafe(32)
    server.listing = listing
    server.resolve = resolve
    return server


def serve(root, listing, resolve):
    with create(listing, resolve) as server, tempfile.TemporaryDirectory(prefix='.dashboard-', dir=root) as temp:
        entry = Path(temp)/'dashboard-url'
        entry.write_text('http://' + server.host + '/#' + server.token + '\n')
        # Keep each viewer on its own loopback origin. Forward these ports in
        # one SSH connection when the operator's browser is on another machine.
        ports = sorted({server.server_port, *(row['port'] for row in listing() if 'port' in row)})
        print(json.dumps(dict(port=server.server_port, entry_file=str(entry), forward_ports=ports)), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
