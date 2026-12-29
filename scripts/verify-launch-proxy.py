#!/usr/bin/env python3
"""Launch a client from Shell and verify routing against two loopback-only fixtures."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import runpy
import sys
import tempfile
from threading import Thread
from urllib.request import urlopen

from application_environment import application_environment
from application_model import install_fixture_entry
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PROBE = 'http://luma-proxy.invalid'
TITLE = 'Luma proxy verified'


@contextmanager
def endpoint(paths):
    """Serve only fixed responses. Never connect to the requested host."""
    seen = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path not in paths:
                self.send_error(404)
                return
            seen.add(self.path)
            body = paths[self.path]
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', seen
        finally:
            server.shutdown()
            thread.join()


def client(origin):
    for url, expected in [(PROBE + '/client', b'proxy'), (origin + '/local', b'direct')]:
        with urlopen(url, timeout=5) as response:
            assert response.read() == expected
    # Keep the installed entry, GTK policy and proxy settings. A fresh test
    # HOME has no unlocked login keyring. Avoid that modal in the disposable
    # profile, which receives only synthetic responses and no credentials.
    name = 'google-chrome.desktop'
    entry = read_entry(name, Path('/usr/share/applications') / name, os.environ)
    argv = entry.argv(os.environ)
    env = application_environment(os.environ, entry, argv[0], browser_gtk=True)
    os.execve(argv[0], [*argv, '--no-first-run', '--no-default-browser-check',
                        '--password-store=basic', '--disable-background-networking',
                        '--disable-gpu', '--ozone-platform=wayland',
                        '--user-data-dir=' + str(Path.home() / 'test-profile'), PROBE + '/browser'], env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.client:
        client(args.client)
        return
    session = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    parent = ROOT/'.local/verification'
    parent.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix='launch-proxy-', dir=parent))/'live'
    responses = {PROBE + '/client': b'proxy', PROBE + '/browser': f'<title>{TITLE}</title>'.encode()}
    with tempfile.TemporaryDirectory() as home, endpoint(responses) as (proxy, routed), \
            endpoint({'/local': b'direct'}) as (origin, local):
        env = {key: proxy for key in ('http_proxy', 'https_proxy', 'all_proxy')}
        env['no_proxy'] = '127.0.0.1,localhost'
        env.update({key.upper(): value for key, value in env.items()})
        env.update(LUMA_EXPERIMENTAL_BROWSER_GTK='1', LUMA_EXPERIMENTAL_WAYLAND_SSD='0')
        with session['launch'](run, Path(home), None, demo=False, extra_env=env,
                               extra_args=['--direct-desktop', '--profile', 'release']) as (_, live), \
                ControlClient(live['runtime']) as control:
            peer = RemoteInput(live, run, control)
            try:
                desk = session['Desktop'](run, live, control, peer)
                name = 'org.luma.ProxyProbe.desktop'
                install_fixture_entry(run/'data', name, 'ProxyProbe',
                                      [sys.executable, '-B', str(Path(__file__).resolve()), '--client', origin],
                                      visible=True)
                desk.request_app(name, query='ProxyProbe')
                wait(lambda: '/local' in local and PROBE + '/client' in routed, 'proxy and direct requests')
                wait(lambda: PROBE + '/browser' in routed, 'Chrome reaches the session proxy', 20)
                wait(lambda: any(w['mapped'] and w['backend'] == 'wayland' and w['title'].startswith(TITLE)
                                 and w.get('launch_instance_generation') for w in desk.state()['windows']),
                     'Chrome displays the synthetic response', 15)
                print('Launcher client used proxy and NO_PROXY. Wayland Chrome rendered the proxy response.')
            finally:
                peer.close(control)


if __name__ == '__main__':
    main()
