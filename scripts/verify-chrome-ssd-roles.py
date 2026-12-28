#!/usr/bin/env python3
"""Run an isolated Chrome B → D → B round trip with one profile and synthetic pages."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import threading
import time

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

PROBE = runpy.run_path(str(Path(__file__).with_name('verify-wayland-ssd.py')))
SESSION = PROBE['SESSION']
ROOT = PROBE['ROOT']
TRIAL = ROOT / '.local/ssd-trial-d'
BETA = TRIAL / 'beta/opt/google/chrome-beta/google-chrome-beta'
PAGE = b'''<!doctype html>
<title>Loading</title>
<style>body { background:#e8eefb; font: 24px sans-serif; text-align:center; }
video { width:200px; display:block; margin:24px auto; }</style>
<h2></h2><video muted playsinline></video>
<script>
const role = location.pathname.slice(1);
const count = Number(localStorage[role] || 0) + 1;
localStorage[role] = count;
const label = "Test " + role + " " + count;
const video = document.querySelector('video');
const canvas = document.createElement('canvas');
canvas.width = 400;
canvas.height = 240;
const ctx = canvas.getContext('2d');
function draw() {
  ctx.fillStyle = '#24488a';
  ctx.fillRect(0, 0, 400, 240);
  ctx.fillStyle = 'white';
  ctx.font = '28px sans-serif';
  ctx.fillText('Local video ' + Math.floor(performance.now()/1000), 42, 125);
}
async function ready() {
  if (role === 'main') {
    draw();
    setInterval(draw, 100);
    video.srcObject = canvas.captureStream(10);
    await video.play();
  }
  document.title = label;
  document.querySelector('h2').textContent = label;
}
document.onkeydown = async e => {
  if (role !== 'main' || e.ctrlKey || e.altKey || e.repeat) return;
  try {
    if (e.key === 'p') window.open('/popup', '_blank', 'popup,width=440,height=260');
    if (e.key === 'v') await video.requestPictureInPicture();
    if (e.key === 'd') {
      const child = await documentPictureInPicture.requestWindow({width:420,height:260});
      child.document.body.innerHTML = '<h2>Local document PiP</h2>';
    }
  } catch(e) { document.title = label + ' ' + e.name; }
};
ready().catch(e => {document.title = e.name});
</script>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ('/main', '/popup', '/app'):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=UTF-8')
        self.send_header('Content-Length', str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *args):
        pass


@contextmanager
def browser(desk, home, url, kind, record):
    session = desk.session
    env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=session['runtime'],
               WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
               WAYLAND_DEBUG='client', XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='Luma',
               XDG_CONFIG_HOME=str(home/'config'), XDG_STATE_HOME=str(home/'state'),
               XDG_DATA_HOME=str(home/'data'), XDG_CACHE_HOME=str(home/'cache'), LANG='C.UTF-8')
    for key in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_SOCKET', 'CHROME_USER_DATA_DIR', 'CHROME_CONFIG_HOME',
                PROBE['FLAG'], 'LUMA_TEST_CSD_OVERRIDE'):
        env.pop(key, None)
    target = f'{url}/{kind}'
    args = [BETA, '--ozone-platform=wayland', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
            '--disable-background-networking', '--disable-component-update',
            f'--user-data-dir={home / "browser"}', '--app=' + target if kind == 'app' else target]
    log = home / 'browser.log'
    with log.open('wb') as output:
        proc = subprocess.Popen(args, env=env, stdout=output, stderr=output, start_new_session=True)
    try:
        try:
            yield proc.pid
        except Exception:
            PROBE['frame'](desk).save(desk.run.parent / 'failure.png')
            raise
        assert proc.wait(timeout=10) == 0
        record['exited_cleanly'] = True
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        pattern = (r'(?:xdg_surface|xdg_toplevel|zxdg_toplevel_decoration_v1|zxdg_decoration_manager_v1)'
                   r'[@#]\d+\.(?:set_mode|configure|ack_configure|set_window_geometry|destroy|'
                   r'get_toplevel_decoration|get_toplevel|set_parent|unset_mode)\(')
        record['trace'] = [line for line in log.read_text(errors='replace').splitlines() if re.search(pattern, line)]


def check(desk, directory, pid, kind, phase, record, multi_window):
    def state():
        return {w['id']: w for w in desk.state()['windows'] if w['pid'] == pid and w['mapped']
                and w['visible'] and w['buffer'] and not w['layout_pending']}

    def closed(ident):
        return not any(w['id'] == ident and w['mapped'] for w in desk.state()['windows'])

    def capture(name):
        time.sleep(.25)
        PROBE['frame'](desk).save(directory / (name + '.png'))

    def close(w, role, system=False):
        ident = w['id']
        x, y, width, _ = PROBE['rect'](w)
        item = record[role] = {'window': w}
        print(directory.name, role, w['title'], PROBE['rect'](w), w['ssd_height'], flush=True)
        capture(role)
        if not w['active']:
            desk.send('mousemove', x + 32, y + 74, 'click', 1)
            time.sleep(.3)
            item['active_after_click'] = state()[ident]['active']
        if not state()[ident]['active']:
            activate_window(desk.control, desk.run, ident, desk.send, overflow='keyboard')
            item['activated_from_dock'] = True
        wait(lambda: state()[ident]['active'], 'focus ' + role, 4)
        if system:
            assert w['ssd_height'] == 38
            desk.send('mousemove', x + 22, y - 19)
            capture(role + '-hover')
            desk.send('click', 1)
            wait(lambda: closed(ident), 'system close ' + role, 4)
            item['red_closed'] = True
            return
        point = [x + width - 16, y + 17]
        desk.send('mousemove', *point)
        capture(role + '-hover')
        desk.send('click', 1)
        time.sleep(.45)
        item['client_point'] = point
        item['client_removed'] = closed(ident)
        item['duplicate_close'] = bool(w['ssd_height'] and item['client_removed'])
        if not item['client_removed']:
            if w['ssd_height'] == 38:
                desk.send('mousemove', x + 22, y - 19, 'click', 1)
                item['fallback'] = 'red'
            else:
                raise AssertionError(f'client close target did not remove {role}')
        wait(lambda: closed(ident), 'close ' + role, 4)
        item['closed'] = True

    label = f'Test {kind} {phase}'
    main = wait(lambda: next((w for w in state().values() if label in w['title']), None), label, 10)
    assert main['backend'] == 'wayland'
    record['marker'] = label
    if kind == 'main':
        roles = [('popup', 'p'), ('document-pip', 'd'), ('video-pip', 'v')]
        if multi_window:
            roles.append(('second-window', 'ctrl+n'))
        if directory.name == 'D':
            roles.extend([('document-pip-red', 'd'), ('video-pip-red', 'v')])
        for role, key in roles:
            desk.send('mousemove', main['x'] + 150, main['y'] + 230, 'click', 1)
            wait(lambda: state()[main['id']]['active'], 'focus main window', 4)
            desk.send('key', key)
            def child():
                return next((w for i, w in state().items() if i != main['id']), None)
            wait(child, role, 5)
            time.sleep(.4)
            if role == 'second-window':
                assert child()['ssd_height'] == main['ssd_height']
            close(child(), role, system=role.endswith('-red'))
            time.sleep(.25)
            assert main['id'] in state()
    close(state()[main['id']], kind)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', action='store_true', help='repeat B three times to isolate profile geometry')
    parser.add_argument('--multi-window', action='store_true', help='also open and close a second ordinary window')
    args = parser.parse_args()
    phases = ('B', 'B1', 'B2') if args.baseline else ('B', 'D', 'B2')
    directory = Path(tempfile.mkdtemp(prefix='chrome-roles-', dir=ROOT/'.local/verification'))
    print(directory, flush=True)
    summary = {'completed': False}
    try:
        with tempfile.TemporaryDirectory(prefix='luma-roles-') as temp, ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            home = Path(temp)
            url = f'http://127.0.0.1:{server.server_port}'
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                summary['version'] = subprocess.check_output([BETA, '--version'], env=dict(os.environ, HOME=temp), text=True).strip()
                for phase, mode in enumerate(phases, 1):
                    path = directory / mode
                    path.mkdir()
                    run = path / 'live'
                    current = summary[mode] = {}
                    env = {PROBE['FLAG']: '1', 'LUMA_TEST_CSD_OVERRIDE': '1' if mode == 'D' else '0'}
                    with SESSION['launch'](run, home, None, demo=False, extra_env=env, extra_args=['--profile', 'debug'],
                                           session_root=TRIAL) as (_, live), ControlClient(live['runtime']) as control:
                        desk = SESSION['Desktop'](run, live, control)
                        current['sha256'] = live['compositor_build']['sha256']
                        assert desk.state()['outputs'][0]['scale'] == 1
                        for kind in ('main', 'app'):
                            record = current[kind] = {}
                            with browser(desk, home, url, kind, record) as pid:
                                check(desk, path, pid, kind, phase, record, args.multi_window)
            finally:
                server.shutdown()
        assert len({summary[p]['sha256'] for p in phases}) == 1
        assert all(summary[p]['main']['main']['window']['ssd_height'] == (38 if p == 'D' else 0) for p in phases)
        summary['completed'] = True
    finally:
        (directory / 'result.json').write_text(json.dumps(summary, indent=2) + '\n')


if __name__ == '__main__':
    main()
