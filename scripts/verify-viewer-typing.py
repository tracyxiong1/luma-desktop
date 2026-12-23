#!/usr/bin/env python3
"""Exercise rapid path entry through the real desktop viewer and Files."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile
import time

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
FILES = runpy.run_path(str(ROOT / 'scripts/verify-remote-files.py'))


def exercise(desk, paths, result, rounds):
    page = desk.page
    lease = desk.leases[-1]
    desk.open_app('Files', FILES['APP'])
    wait(lambda: desk.files_ui().get('places'), 'Files locations')
    for index, path in enumerate(paths * rounds):
        immediate = index >= len(paths)
        page.keyboard.press('Control+l')
        wait(lambda: desk.files_ui()['ui']['address']['focused'], 'Files address focus')
        page.keyboard.press('Control+a')
        start = time.monotonic()
        page.keyboard.type(str(path))
        sent = time.monotonic()
        if not immediate:
            wait(lambda: desk.files_ui()['ui']['addressText'] == str(path), 'exact typed path', 10)
        submitted = time.monotonic()
        page.keyboard.press('Enter')
        wait(lambda: desk.files_ui()['path'] == str(path) and
             desk.files_ui()['ui']['listingFocused'], 'entered destination')
        navigated = time.monotonic()
        assert desk.files_ui()['ui']['addressText'] == str(path)
        owner = desk.owner()
        assert desk.leases == [lease] and owner['phase'] == 'active' and owner['browser_lease'] == lease
        assert not desk.errors, desk.errors
        result['entries'].append(dict(chars=len(str(path)), typing_ms=round((sent-start)*1000),
                                      catchup_ms=None if immediate else round((submitted-sent)*1000),
                                      enter_to_directory_ms=round((navigated-submitted)*1000)))
        print(result['entries'][-1], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', action='store_true')
    parser.add_argument('--rounds', type=int, default=2,
                        help='first check the draft, then submit immediately in subsequent rounds')
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('--rounds must be positive')
    base = Path(tempfile.mkdtemp(dir=ROOT/'.local/verification', prefix='viewer-typing-'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    paths = [home/('folder-' + str(i) + '-' + 'abcdefghij' * size) for i, size in enumerate((1, 6, 12, 18))]
    for path in paths:
        path.mkdir(parents=True)
    result = dict(passed=False, chrome=args.chrome, entries=[])
    try:
        with sync_playwright() as playwright, FILES['LAUNCH'](
                run, home, None, remote=True, extra_args=('--profile','release')) as (_, session), \
                ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright, chromium_executable='/usr/bin/google-chrome' if args.chrome else None)
            try:
                desk = FILES['Viewer'](run, session, control, browser.page)
                browser.focus()
                exercise(desk, paths, result, args.rounds)
            finally:
                browser.close()
        transport = json.loads((run/'remote-transport.json').read_text())
        result['transport'] = {k: transport[k] for k in (
            'reason', 'pong_count', 'max_pong_rtt_ms', 'browser_receipt_count',
            'joined_key_messages', 'peak_key_batch', 'discarded_input_bytes')}
        assert transport['pong_count'] and transport['browser_receipt_count']
        assert not transport['discarded_input_bytes']
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
