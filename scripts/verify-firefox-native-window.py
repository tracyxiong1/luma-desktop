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
CLIPBOARD_TEXT = '文档 资料 #1 + %2F.html'


def clipboard_round_trip(desk, report, window_id, files_id, active_page):
    def copy(app):
        before = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+a', 'key', 'ctrl+c')
        after = wait(lambda: (value if (value := desk.control.request('metrics')['clipboard_generation'])
                              > before else None), app + ' publishes a clipboard selection')
        report.setdefault('copies', []).append(dict(app=app, before=before, after=after))

    def address():
        return SESSION['read'](desk.run/'files-state.json').get('ui', {}).get('addressText')

    desk.send('key', 'Tab')
    active_page(CLIPBOARD_TEXT)
    copy('Firefox')
    activate_window_menu(desk.control, desk.run, files_id, desk.send)
    desk.send('key', 'ctrl+l', 'key', 'ctrl+a', 'key', 'ctrl+v')
    wait(lambda: address() == CLIPBOARD_TEXT, 'Files receives the Firefox text')
    report['steps'].append('Files received ' + address())
    # Distinguish the new selection from Firefox's original clipboard offer.
    desk.send('key', 'End', 'key', 'x')
    wait(lambda: address() == CLIPBOARD_TEXT + 'x', 'Files edits the pasted text')
    copy('Files')
    activate_window_menu(desk.control, desk.run, window_id, desk.send)
    active_page(CLIPBOARD_TEXT)
    desk.send('key', 'ctrl+a', 'key', 'ctrl+v')
    active_page(CLIPBOARD_TEXT + 'x')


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
    if report['clipboard']:
        clipboard_round_trip(desk, report, window_id, files['id'], active_page)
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
    parser.add_argument('--clipboard', action='store_true',
                        help='copy Unicode text to Files and paste an edited selection back into Firefox')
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
<input autofocus><input value="CLIPBOARD_TEXT"><script>
for (const field of document.querySelectorAll('input')) {
    function update() { document.title = 'Firefox input | ' + (field.value || 'ready'); }
    field.addEventListener('input', update);
    field.addEventListener('focus', update);
    if (document.activeElement === field) update();
}
</script>""".replace('CLIPBOARD_TEXT', CLIPBOARD_TEXT), encoding='utf-8')
    install_fixture_entry(profile/'data', DESKTOP, 'Firefox ESR verification',
                          ['/usr/bin/env', 'MOZ_ENABLE_WAYLAND=1', binary, '--no-remote',
                           '--profile', browser, '--new-window', page.as_uri()],
                          visible=True, app_ids=('firefox', 'firefox-default', 'firefox-esr'))
    report = dict(passed=False, steps=[], remote_input=args.remote_input, clipboard=args.clipboard,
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
