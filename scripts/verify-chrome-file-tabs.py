#!/usr/bin/env python3
"""Verify Files hands local HTML to the running system Chrome on Wayland."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

fixture = runpy.run_path(str(Path(__file__).with_name('verify-chromium-document-recovery.py')))
helpers = fixture['helpers']
chrome = Path('/usr/bin/google-chrome')


def exercise(desk, home, report):
    files = desk.open_app('Files', fixture['recovery'].FILES)

    def focused(title):
        def match():
            windows = [w for w in desk.control.state()['state']['windows']
                       if w['mapped'] and w['app_id'] == 'google-chrome']
            report['last_windows'] = [{k: w[k] for k in ('id', 'pid', 'title', 'active', 'backend')}
                                      for w in windows]
            if len(windows) == 1 and windows[0]['active'] and windows[0]['title'].startswith(title):
                return windows[0]
        window = wait(match, 'foreground Chrome tab ' + title, 20)
        assert window['backend'] == 'wayland'
        assert Path(f"/proc/{window['pid']}/exe").resolve() == Path('/opt/google/chrome/chrome').resolve(strict=True)
        identity = [window['id'], window['pid']]
        assert report.setdefault('window_pid', identity) == identity
        report['steps'].append(window['title'])

    for name, title, key in report['pages']:
        fixture['documents'].launch_from_files(desk, files, home/name)
        focused(title)
        desk.send('key', key)
        focused(title + ' | ' + key)
    for key, title in [('ctrl+1', 'Alpha | a'), ('ctrl+2', 'Beta | b'), ('ctrl+w', 'Alpha | a')]:
        desk.send('key', key)
        focused(title)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='chrome-file-tabs-', dir=fixture['ROOT']/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir()
    report = dict(passed=False, remote=args.remote_input, steps=[],
                  version=subprocess.check_output([chrome, '--version'], text=True).strip(),
                  pages=[('Alpha 中文 #1.html', 'Alpha', 'a'), ('Beta 100%.html', 'Beta', 'b')])
    originals = {}
    for name, title, _ in report['pages']:
        fixture['local_page'](home/name, title)
        originals[name] = (home/name).read_bytes()
    try:
        options = ('--profile', 'release', '--chromium-executable', str(chrome))
        with helpers.launch(run, home, profile, remote=args.remote_input, demo=False,
                            extra_args=options) as (_, session), ControlClient(session['runtime']) as control:
            (profile/'config/mimeapps.list').write_text(
                '[Default Applications]\ntext/html=org.luma.Chromium.desktop;\n')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(helpers.Desktop(run, session, control, remote), home, report)
            finally:
                if remote:
                    remote.close(control)
        assert all((home/name).read_bytes() == data for name, data in originals.items())
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
