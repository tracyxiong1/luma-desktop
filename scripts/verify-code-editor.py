#!/usr/bin/env python3
"""Open a text file in an unmodified VS Code binary and save via the browser desktop."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path, help='VS Code executable, not its command line wrapper')
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    base = Path(tempfile.mkdtemp(prefix='code-editor-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run, user = (base/name for name in ('home', 'profile', 'live', 'user'))
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    (user/'User').mkdir(parents=True)
    (user/'User/settings.json').write_text(json.dumps({
        'telemetry.telemetryLevel': 'off', 'update.mode': 'none',
        'workbench.startupEditor': 'none', 'workbench.tips.enabled': False,
        'extensions.autoCheckUpdates': False, 'extensions.autoUpdate': False,
    }))
    doc = home/'luma-sample.txt'
    doc.write_text('original')
    desktop_id = 'org.luma.VerifyCode.desktop'
    install_fixture_entry(profile/'data', desktop_id, 'Luma Code Test',
                          [binary, '--ozone-platform=wayland', '--disable-gpu', '--disable-extensions',
                           '--skip-welcome', '--skip-release-notes', '--user-data-dir', user,
                           '--extensions-dir', base/'extensions', doc],
                          visible=True, app_ids=('code', 'Code', 'code-url-handler'))
    report = dict(passed=False)
    try:
        with SESSION['launch'](run, home, profile, demo=False,
                               extra_args=('--direct-desktop', '--profile', 'release')) as (_, live), \
                ControlClient(live['runtime']) as control, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            page = browser.new_page(viewport=dict(width=1280, height=900))
            page.goto((run/'remote-url').read_text().strip())
            page.locator('body[data-state=connected]').wait_for(timeout=25000)
            desk = SESSION['Desktop'](run, live, control, ViewerInput(page))
            try:
                desk.request_app(desktop_id, query='luma code test')
                def editor():
                    return next((w for w in desk.state()['windows'] if w['active'] and w['mapped']
                                 and doc.name in w['title'] and w['backend'] == 'wayland'), None)
                window = wait(editor, 'active Wayland editor with the requested file', 40)
                report['app_id'] = window['app_id']
                assert Path('/proc', str(window['pid']), 'exe').resolve() == binary
                page.wait_for_timeout(1200)
                desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', 'luma verified', 'key', 'ctrl+s')
                wait(lambda: doc.read_text() == 'luma verified', 'keyboard edit persisted to the same file')
                report['saved'] = True
                desk.send('key', 'alt+F4')
                wait(lambda: all(w['id'] != window['id'] for w in desk.state()['windows']), 'editor closed')
            except Exception:
                page.screenshot(path=base/'failure.png')
                raise
            finally:
                browser.close()
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
