#!/usr/bin/env python3
"""Exercise Qt's native Wayland title bar on a real catalog-launched client."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.LauncherProbe'


def exercise(desk, portal, dark):
    run, live = desk.run, desk.session
    install_fixture_entry(run / 'data', APP_ID + '.desktop', 'WidgetTrial',
                          [ROOT / '.local/venv/bin/python', ROOT / 'tests/clients/launcher_probe.py'],
                          visible=True, app_ids=[APP_ID])

    def shell():
        return SESSION['read'](run / 'shell-state.json')

    wait(lambda: shell().get('application_service_ready'), 'catalog')
    if dark:
        (run / 'config/luma').mkdir(parents=True, exist_ok=True)
        write_private_json(run / 'config/luma/appearance.json', dict(version=1, scheme='dark'))
    desk.send('key', 'Super_L+F6')
    wait(lambda: shell()['switcher_ui']['dock_focus'] == 'launcher', 'Launcher button')
    desk.send('key', 'space')
    wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused'], 'Launcher focus')
    desk.send('type', '--clearmodifiers', 'WidgetTrial')
    wait(lambda: [e['desktop_id'] for e in shell().get('filtered_catalog', [])] == [APP_ID + '.desktop'],
         'unique Qt client')
    desk.send('key', 'Return')
    target = wait(lambda: desk.window(APP_ID), 'real Qt window')['id']

    def current():
        return next((w for w in desk.state()['windows'] if w['id'] == target and w['mapped']), None)

    def click(index):
        def painted():
            w = current()
            if not w or not w['active'] or w['layout_pending']:
                return None
            frame = capture(live['display'], live['xauthority'], None, live['host_window'])
            # Qt 6.11 Adwaita with Settings, or the stock default without it.
            x = w['x'] + (24 + 36 * index if portal else w['width'] - (17, 63, 40)[index])
            y = w['y'] + (20 if portal else 15)
            if portal:
                expected = ((255, 96, 89), (255, 189, 68), (40, 200, 64))
                for offset, color in enumerate(expected):
                    cx = w['x'] + 24 + 36 * offset
                    patch = frame.crop((cx - 8, y - 8, cx + 8, y + 8)).convert('RGB')
                    if sum(n for n, rgb in patch.getcolors(256) if rgb == color) < 55:
                        return None
                if (frame.convert('L').getpixel((w['x'] + 135, y)) < 128) != dark:
                    return None
                return frame, x, y
            region = frame.crop((x - 6, y - 6, x + 6, y + 6)).convert('L')
            low, high = region.getextrema()
            return (frame, x, y) if high - low > 75 else None

        frame, x, y = wait(painted, f'visible title button {index}')
        if not (run / 'title.png').exists():
            frame.save(run / 'title.png')
        desk.send('mousemove', x, y, 'click', 1)

    for state in (True, False):
        click(2)
        wait(lambda: (w := current()) and w['maximized'] == state and not w['layout_pending'], 'toggle maximize')
    click(1)
    wait(lambda: (w := current()) and w['minimized'], 'minimize')
    activate_window(desk.control, run, target, desk.send)
    click(0)
    wait(lambda: not current(), 'close original Qt window')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--with-portal', action='store_true')
    parser.add_argument('--dark', action='store_true')
    args = parser.parse_args()
    if args.dark and not args.with_portal:
        parser.error('--dark requires --with-portal')
    directory = ROOT / '.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='qt-decorations-', dir=directory))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir(mode=0o700)
    flags = ['--profile', 'release']
    if args.with_portal:
        flags.append('--with-portal')
    result = dict(passed=False, portal=args.with_portal, dark=args.dark)
    try:
        with SESSION['launch'](run, home, None, demo=False, extra_args=flags) as (_, live):
            with ControlClient(live['runtime']) as control:
                exercise(SESSION['Desktop'](run, live, control, None), args.with_portal, args.dark)
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
