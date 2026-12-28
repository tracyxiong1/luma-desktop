#!/usr/bin/env python3
"""Compare Chrome's own close target with B or an isolated D compositor."""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import runpy
import tempfile
import time

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

SPEC = importlib.util.spec_from_file_location('wayland_ssd', Path(__file__).with_name('verify-wayland-ssd.py'))
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)
SESSION = PROBE.SESSION
ROOT = PROBE.ROOT


def tab_and_close(desk, directory, home, args, result):
    report = result['chrome'] = {}
    with PROBE.application(desk, 'chrome', args, home, report) as window:
        def current():
            return next((w for w in desk.state()['windows'] if w['id'] == window['id'] and w['mapped']), None)

        def title():
            w = current()
            return w and w['active'] and w['title']

        def snapshot(name):
            time.sleep(.28)
            PROBE.frame(desk).save(directory / (name + '.png'))

        assert window['ssd_height'] == (PROBE.HEIGHT if args.override else 0), window
        assert 'about:blank' in window['title'], window
        snapshot('initial')
        # Keep protocol geometry and serials only. No URLs, keyboard data or unrelated messages.
        lines = (home / 'client.log').read_text(errors='replace').splitlines()
        report['mapping'] = [line for line in lines if re.search(
            r'(?:xdg_surface|xdg_toplevel|zxdg_toplevel_decoration_v1)[@#]\d+\.(?:set_mode|configure|ack_configure|set_window_geometry)\(', line)]
        print('Chrome', report['chrome_version'], report['mapping'][:10], flush=True)
        x, y, width, _ = PROBE.rect(window)
        scale = result['output']['scale']
        desk.send('key', 'ctrl+t')
        new = wait(lambda: t if (t := title()) and 'New Tab' in t else None, 'Ctrl+T adds a tab', 5)
        snapshot('two-tabs')
        desk.send('mousemove', round((x + 147) * scale), round((y + 21) * scale), 'click', 1)
        original = wait(lambda: t if (t := title()) == window['title'] else None, 'first tab by pointer', 5)
        desk.send('key', 'ctrl+Tab')
        again = wait(lambda: t if (t := title()) == new else None, 'second tab by keyboard', 5)
        desk.send('key', 'ctrl+w')
        restored = wait(lambda: t if (t := title()) == original else None, 'Ctrl+W restores first tab', 5)
        report['tabs'] = [new, original, again, restored]

        # This site is calibrated for the stock 151 build at 1x with this exact test environment.
        # A miss alone is not evidence that Chrome removed its buttons.
        close = [round((x + width - 16) * scale), round((y + 20) * scale)]
        report['client_close_point'] = close
        desk.send('mousemove', *close)
        snapshot('client-close-hover')
        desk.send('click', 1)
        deadline = time.monotonic() + 2
        while current() and time.monotonic() < deadline:
            time.sleep(.05)
        report['client_close_removed_window'] = not current()
        print('Chrome own close target removed window:', report['client_close_removed_window'], flush=True)
        result['duplicate_close'] = bool(window['ssd_height'] and report['client_close_removed_window'])
        if not args.override:
            assert report['client_close_removed_window'], 'recalibrate against the baseline screenshot'

    trace = '\n'.join(report['trace'])
    assert re.search(r'zxdg_toplevel_decoration_v1[@#]\d+\.set_mode\(1\)', trace), trace
    modes = re.findall(r'zxdg_toplevel_decoration_v1[@#]\d+\.configure\((\d+)\)', trace)
    assert modes and modes[0] == ('2' if args.override else '1'), trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test-host', action='store_true', help='use the same isolated build for B and D')
    parser.add_argument('--override', action='store_true', help='require a separate D experiment compositor')
    parser.add_argument('--remote-2x', action='store_true', help='use RFB input at 2x output scale')
    parser.add_argument('--browser', type=Path, default=Path(PROBE.CHROME), help='stock Chrome or Chromium executable')
    args = parser.parse_args()
    PROBE.CHROME = str(args.browser.absolute())
    session_root = ROOT / '.local/ssd-trial-d' if args.override or args.test_host else ROOT
    if not (session_root / 'target/debug/luma-compositor').is_file():
        parser.error(f'missing debug build under {session_root}')
    parent = ROOT / '.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='chrome-ssd-', dir=parent))
    print(directory, flush=True)
    result = {'group': 'D' if args.override else 'B', 'completed': False,
              'input': 'RFB' if args.remote_2x else 'XTEST'}
    env = {PROBE.FLAG: '1', 'LUMA_TEST_CSD_OVERRIDE': '1' if args.override else '0'}
    run = directory / 'live'
    try:
        with tempfile.TemporaryDirectory(prefix='luma-chrome-ssd-') as temp:
            home = Path(temp)
            with SESSION['launch'](run, home, None, demo=False, extra_env=env, remote=args.remote_2x,
                                   extra_args=['--profile', 'debug'], session_root=session_root) as (_, live), \
                    ControlClient(live['runtime']) as control:
                result['core_sha256'] = live['compositor_build']['sha256']
                remote = RemoteInput(live, run, control) if args.remote_2x else None
                try:
                    desk = SESSION['Desktop'](run, live, control, remote)
                    if remote:
                        helpers = runpy.run_path(str(ROOT / 'scripts/verify-electron-window-frame.py'))
                        helpers['configure_scale'](desk, 2)
                    result['output'] = desk.state()['outputs'][0]
                    assert result['output']['scale'] == (2 if remote else 1)
                    tab_and_close(desk, directory, home / 'chrome', args, result)
                    if args.override:
                        # Use another profile to check the system buttons independently.
                        report = result['second_window'] = {}
                        profile = home / 'second'
                        with PROBE.application(desk, 'chrome', args, profile, report):
                            PROBE.exercise(desk, directory, 'chrome', report, profile)
                finally:
                    if remote:
                        assert remote.close(control)['phase'] == 'fenced'
        result['completed'] = True
        print('Takeover:', 'rejected: duplicate close' if result['duplicate_close'] else
              'requires visual review' if args.override else 'baseline control')
    finally:
        (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
