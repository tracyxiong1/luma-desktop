#!/usr/bin/env python3
"""Compare typing at the saved title and at field focus in upstream X11 Chrome."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import tempfile
import time

from playwright.sync_api import sync_playwright
from browser_fixture import BrowserFixture

ROOT = Path(__file__).resolve().parents[1]
CHROME = '/usr/bin/google-chrome-stable'


def exercise(desk, base, results):
    results['version'] = desk.browser.version
    fixture = (ROOT/'tests/fixtures/chrome-tab-input.html').read_bytes()
    first = base/'first.html'
    first.write_bytes(fixture)
    desk.focus('.*Google Chrome')
    desk.page.goto(first.as_uri())
    desk.page.locator("input").click()

    def send(*args):
        return subprocess.check_output(['xdotool', *args], env=desk.env, text=True, timeout=3).strip()

    window = send('getwindowfocus')

    def title():
        return send('getwindowname', window).removesuffix(' - Google Chrome')

    def expect(*names):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = title()
            if current in names:
                return current
            time.sleep(.005)
        raise AssertionError((names, current))

    expect('first.html | ready')
    send('type', '--clearmodifiers', '--', 'workingnow')
    expect('first.html | workingnow')
    for i, gate in enumerate(['title', 'focus'] * 3):
        path = base/f'review-{i}.html'
        path.write_bytes(fixture)
        prefix = path.name + ' | '
        tab = desk.page.context.new_page()
        tab.goto(path.as_uri())
        tab.bring_to_front()
        tab.locator("input").click()
        expect(prefix + 'ready')
        send('type', '--clearmodifiers', '--', 'review')
        expect(prefix + 'review')
        send('key', 'ctrl+w')
        expect('first.html | workingnow')
        start = time.monotonic()
        send('key', '--delay', '1', 'ctrl+shift+t')
        ready = prefix + 'reopened focused'
        observed = expect(prefix + 'review', ready) if gate == 'title' else expect(ready)
        elapsed = round(1000 * (time.monotonic() - start), 1)
        send('key', 'ctrl+a')
        send('type', '--clearmodifiers', '--', 'restored')
        time.sleep(.4)
        final = title()
        assert send('getwindowfocus') == window
        row = dict(gate=gate, observed=observed, elapsed_ms=elapsed, final=final)
        results['trials'].append(row)
        print(row, flush=True)
        assert final.startswith(prefix + 'reopened '), row
        if observed == ready:
            assert final == prefix + 'reopened restored', row
        send('key', 'ctrl+w')
        expect('first.html | workingnow')


def main():
    runs = ROOT/'.local/verification'
    runs.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='chrome-reopen-x11-', dir=runs))
    print(base, flush=True)
    results = dict(trials=[], passed=False)
    try:
        with sync_playwright() as playwright, closing(BrowserFixture(
                base, playwright, chromium_executable=CHROME)) as desk:
            exercise(desk, base, results)
        results['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
