#!/usr/bin/env python3
"""Exercise an interrupted HTTP download in system Chrome and the real Files listing."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
from threading import Event, Thread
from urllib.parse import quote

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

tabs = runpy.run_path(str(Path(__file__).with_name('verify-chrome-file-tabs.py')))
fixture, helpers, chrome = tabs['fixture'], tabs['helpers'], tabs['chrome']
NAME = 'Large 中文 #1.txt'
SAVED = 'Large 中文 #1 (1).txt'
SIZE = 24 * 1024 * 1024
CUT = 4 * 1024 * 1024
ETAG = '"luma-resume-v1"'


def exercise(desk, home, report):
    downloads = home/tabs['DOWNLOADS']
    original = downloads/NAME
    target = downloads/SAVED
    files = desk.open_app('Files', fixture['recovery'].FILES)
    fixture['documents'].launch_from_files(desk, files, home/'Start.html')
    browser = wait(lambda: desk.window('google-chrome'), 'Chrome on Wayland', 25)
    assert browser['backend'] == 'wayland'
    assert Path(f"/proc/{browser['pid']}/exe").resolve() == Path('/opt/google/chrome/chrome').resolve(strict=True)
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    desk.send('key', 'ctrl+alt+l')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)

    def rows():
        state = fixture['recovery'].files_state(desk.run)
        return {row['name']: row for row in state.get('rows', [])}

    wait(lambda: NAME in rows(), 'Files lists the existing file')
    activate_window_menu(desk.control, desk.run, browser['id'], desk.send)
    release = Event()
    requests = report['requests'] = []
    # Different bytes on either side of the cut expose a repeated prefix or a gap.
    content = b''.join(f'{i:08d} Luma resume test\n'.encode() * 256 for i in range(4096))[:SIZE]
    assert len(content) == SIZE
    report.update(size=SIZE, interrupted_at=CUT)

    class Download(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            if self.path != '/download':
                self.send_error(404)
                return
            value = self.headers.get('Range', '')
            match = re.fullmatch(r'bytes=(\d+)-', value)
            start = int(match[1]) if match else 0
            status = 206 if match else 200
            requests.append(dict(range=value, start=start, validator=self.headers.get('If-Range'), status=status))
            self.send_response(status)
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(NAME))
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('ETag', ETAG)
            self.send_header('Connection', 'close')
            self.send_header('Last-Modified', 'Mon, 01 Jan 2024 00:00:00 GMT')
            self.send_header('Content-Length', str(SIZE-start))
            if match:
                self.send_header('Content-Range', f'bytes {start}-{SIZE-1}/{SIZE}')
            self.end_headers()
            if len(requests) == 1:
                self.wfile.write(content[:CUT])
                release.wait(30)
                self.close_connection = True
            else:
                self.wfile.write(content[start:])

    with ThreadingHTTPServer(('127.0.0.1', 0), Download) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            desk.send('key', 'ctrl+l')
            desk.send('type', '--clearmodifiers', '--', f'http://127.0.0.1:{server.server_port}/download')
            desk.send('key', 'Return')
            wait(lambda: requests, 'Chrome requests the fixture')
            partial = wait(lambda: next((p for p in downloads.glob('*.crdownload') if p.stat().st_size == CUT), None),
                           'Chrome writes a partial download')
            report['partial'] = partial.name
            def partial_visible():
                current = fixture['recovery'].files_state(desk.run)
                return next((r for r in current['ui']['visibleRows'] if r['name'] == partial.name
                             and r['typeLabel'] == 'Incomplete download' and not r['typeTruncated']), None)

            wait(partial_visible, 'Files labels the incomplete download')
            assert not target.exists() and original.read_bytes() == b'original'
            release.set()
            wait(target.exists, 'Chrome completes the interrupted download', 25)
        finally:
            release.set()
            server.shutdown()
            thread.join()
    assert [item['status'] for item in requests] == [200, 206], requests
    assert requests[1]['start'] == CUT and requests[1]['validator'] == ETAG, requests
    assert original.read_bytes() == b'original' and target.read_bytes() == content
    report['sha256'] = hashlib.sha256(content).hexdigest()
    wait(lambda: set(rows()) == {NAME, SAVED}, 'Files replaces the temporary entry')
    completed = rows()[SAVED]
    assert completed['size'] == SIZE and completed['type_label'] == rows()[NAME]['type_label']
    assert completed['type_label'] != 'Incomplete download'
    report['completed'] = dict(name=SAVED, kind=completed['type_label'], size=completed['size'])
    assert {p.name for p in downloads.iterdir()} == {NAME, SAVED}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='chrome-resume-', dir=fixture['ROOT']/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    (home/tabs['DOWNLOADS']).mkdir(parents=True)
    (home/tabs['DOWNLOADS']/NAME).write_bytes(b'original')
    fixture['local_page'](home/'Start.html', 'Start')
    report = dict(passed=False, remote=args.remote_input,
                  version=subprocess.check_output([chrome, '--version'], text=True).strip())
    try:
        with helpers.launch(run, home, profile, remote=args.remote_input, demo=False,
                            extra_args=('--profile', 'release', '--chromium-executable', str(chrome), '--with-portal')) as (_, session), \
                ControlClient(session['runtime']) as control:
            (profile/'config/user-dirs.dirs').write_text(f'XDG_DOWNLOAD_DIR="$HOME/{tabs["DOWNLOADS"]}"\n')
            (profile/'config/mimeapps.list').write_text('[Default Applications]\ntext/html=org.luma.Chromium.desktop;\n')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(helpers.Desktop(run, session, control, remote), home, report)
            finally:
                if remote:
                    remote.close(control)
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2, ensure_ascii=False)+'\n')


if __name__ == '__main__':
    main()
