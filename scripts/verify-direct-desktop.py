#!/usr/bin/env python3
"""Check the direct browser desktop on first login, relogin and a fresh preview."""
import json
from pathlib import Path
import runpy
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from profile_record import read_private_json, write_private_json
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def main():
    base = Path(tempfile.mkdtemp(prefix='direct-desktop-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    profile = base/'profile'
    pins = profile/'config/luma/dock-pins.json'
    report = {}
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        for name in ('first', 'return', 'temporary'):
            run = base/name
            saved = profile if name != 'temporary' else None
            with session['launch'](run, home, saved, demo=False,
                                   extra_args=('--direct-desktop', '--profile', 'release')) as (_, state):
                assert state['session_profile'] == (str(saved) if saved else None)
                url = (run/'remote-url').read_text().strip()
                assert urlsplit(url).query == 'lite=1&hd=1'
                page = browser.new_page(viewport=dict(width=1024, height=768))
                page.goto(url)
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                caps = page.evaluate("async () => (await (await fetch('/session')).json()).transport.browser")
                assert caps['named_cursor'] and caps['recovery_quality'] == 6
                expected = ['org.luma.'+app+'.desktop' for app in ('Files', 'Terminal', 'Notes', 'Settings')]
                if name == 'return':
                    expected = expected[::-1]
                def ready():
                    shell = session['read'](run/'shell-state.json')
                    buttons = shell.get('switcher_ui', {}).get('dock_buttons', [])
                    return [b['pin_id'] for b in buttons] == expected
                wait(ready, 'rendered Dock order')
                report[name] = expected
                page.close()
            if name == 'first':
                doc = read_private_json(pins, 4096)
                doc['entries'].reverse()
                write_private_json(pins, doc)
            else:
                assert read_private_json(pins, 4096) == doc
            (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        browser.close()


if __name__ == '__main__':
    main()
