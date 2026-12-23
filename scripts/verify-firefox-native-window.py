#!/usr/bin/env python3
"""Launch standalone Firefox from Luma and resume typing after switching to Files."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from application_model import install_fixture_entry
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DESKTOP = 'org.luma.VerifyFirefox.desktop'


def exercise(desk, binary, report):
    desk.request_app(DESKTOP)
    def active_page(text):
        def match():
            windows = [w for w in desk.state()['windows'] if w['mapped'] and w['active']]
            report['foreground'] = [{k: w[k] for k in ('id', 'pid', 'app_id', 'title', 'backend')} for w in windows]
            return next((w for w in windows if w['visible'] and w['buffer']
                         and w['title'].split(' — ')[0] == 'Firefox input | ' + text), None)
        window = wait(match, 'Firefox input ' + text, 25)
        assert window['backend'] == 'wayland'
        assert Path(f"/proc/{window['pid']}/exe").resolve(strict=True) == binary
        identity = [window['id'], window['pid']]
        assert report.setdefault('window_pid', identity) == identity
        wait(lambda: window['id'] in desk.control.request('metrics')['presented_windows'], 'Firefox is presented')
        report['steps'].append(window['title'])
        return window['id']

    window_id = active_page('ready')
    wait(lambda: any(row['desktop_id'] == DESKTOP and window_id in row['mapped_window_ids']
                     for row in desk.state()['applications']), 'Launcher entry owns the Firefox window')
    desk.send('key', 'a')
    active_page('a')
    files = desk.open_app('Files', 'org.luma.Files')
    wait(lambda: any(w['id'] == files['id'] and w['active'] for w in desk.state()['windows']), 'Files has focus')
    report['steps'].append('Files focused')
    activate_window_menu(desk.control, desk.run, window_id, desk.send)
    active_page('a')
    desk.send('key', 'b')
    active_page('ab')
    desk.send('key', 'BackSpace')
    active_page('a')
    desk.send('type', '--clearmodifiers', '--', 'bcde12345')
    active_page('abcde12345')
    if desk.remote:
        owner = desk.control.request('remote_input_status')['remote_input']
        assert owner['phase'] == 'active' and owner['browser_lease'] == desk.remote.lease
        assert owner['source_epoch'] == desk.remote.active['source_epoch']
        report['same_input_owner'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('firefox', type=Path)
    parser.add_argument('--remote-input', action='store_true',
                        help='send mouse and keyboard events over the authenticated remote gateway')
    args = parser.parse_args()
    binary = args.firefox.resolve(strict=True)
    verification = ROOT/'.local/verification'
    verification.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='firefox-native-window-', dir=verification))
    print(base, flush=True)
    home, profile, browser, run = (base/name for name in ('home', 'profile', 'firefox', 'session'))
    home.mkdir()
    browser.mkdir()
    SessionProfile(profile).close()
    (browser/'user.js').write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("browser.aboutwelcome.enabled", false);\n'
        'user_pref("datareporting.policy.dataSubmissionEnabled", false);\n')
    page = home/'input.html'
    page.write_text("""<!doctype html><meta charset="utf-8"><title>Starting</title>
<input autofocus><script>
const field = document.querySelector('input');
function update() { document.title = 'Firefox input | ' + (field.value || 'ready'); }
field.addEventListener('input', update);
field.addEventListener('focus', update);
if (document.activeElement === field) update();
</script>""")
    install_fixture_entry(profile/'data', DESKTOP, 'Firefox ESR verification',
                          ['/usr/bin/env', 'MOZ_ENABLE_WAYLAND=1', binary, '--no-remote',
                           '--profile', browser, '--new-window', page.as_uri()],
                          visible=True, app_ids=('firefox', 'firefox-default', 'firefox-esr'))
    report = dict(passed=False, steps=[], remote_input=args.remote_input,
                  firefox_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                  version=subprocess.check_output([binary, '--version'], text=True, timeout=5).strip())
    try:
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=('--profile', 'release')) as (_, session), \
                ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION['Desktop'](run, session, control, remote), binary, report)
            finally:
                if remote:
                    remote.close(control)
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()
