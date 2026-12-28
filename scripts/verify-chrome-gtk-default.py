#!/usr/bin/env python3
"""Compare Chrome title controls on disposable profiles in a Luma session."""
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
BROWSER = '/usr/bin/google-chrome-stable'
CASES = [
    ('luma', 'Luma', [], {}),
    ('compat', 'Luma:GNOME', [], {}),
    ('terms', 'Luma:GNOME', [], {}),
    ('gtk-theme', 'Luma', [], {'GTK_THEME': 'Luma'}),
    ('gtk-version', 'Luma', ['--gtk-version=3'], {}),
    ('compat-gtk3', 'Luma:GNOME', ['--gtk-version=3'], {}),
]


def trial(desk, root, home, name, desktop, flags, extra, record):
    home.mkdir(mode=0o700, exist_ok=True)
    scale = desk.state()['outputs'][0]['scale']
    live = desk.session
    defaults = Path(live['runtime'])/'desktop-defaults'
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home/'config'), XDG_DATA_HOME=str(home/'data'),
               XDG_STATE_HOME=str(home/'state'), XDG_CACHE_HOME=str(home/'cache'), XDG_SESSION_TYPE='wayland',
               XDG_CURRENT_DESKTOP=desktop, XDG_CONFIG_DIRS=f'{defaults}:/etc/xdg',
               XDG_DATA_DIRS=f'{defaults}:{ROOT}/ui/gtk:/usr/local/share:/usr/share',
               XDG_RUNTIME_DIR=live['xdg_runtime_dir'], WAYLAND_DISPLAY=live['wayland_display'],
               DBUS_SESSION_BUS_ADDRESS=live['dbus_address'])
    for key in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_SOCKET', 'CHROME_USER_DATA_DIR', 'CHROME_CONFIG_HOME',
                'LD_LIBRARY_PATH', 'GTK_THEME', 'GTK_PATH', 'GSETTINGS_SCHEMA_DIR', 'GDK_BACKEND'):
        env.pop(key, None)
    env.update(extra)
    cmd = [BROWSER] if name == 'terms' else [BROWSER, '--no-first-run', *flags, 'about:blank']
    record.update(desktop=desktop, switches=cmd[1:-1], extra_environment=extra)
    with (home/'browser.log').open('wb') as log:
        proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=log, start_new_session=True)
    try:
        def window():
            return next((w for w in desk.state()['windows'] if w['role'] == 'application' and w['mapped']
                         and (name == 'terms' or w['pid'] == proc.pid)
                         and w['buffer'] and not w['layout_pending']), None)

        def point(w, x, y):
            return round((w['x']+x)*scale), round((w['y']+y)*scale)

        def shot(tag):
            time.sleep(.3)
            image = capture(live['display'], live['xauthority'], None, live['host_window']).convert('RGB')
            image.save(root/f'{name}-{tag}.png')
            return image

        wait(window, 'Chrome toplevel', 12)
        time.sleep(.6)
        w = wait(window, 'Chrome layout', 5)
        assert w['backend'] == 'wayland' and not w.get('ssd_height'), w
        if name == 'terms':
            assert 'Terms of Service' in w['title'], w
            record['window'] = w
            shot('shown')
            if not w['active']:
                activate_window(desk.control, desk.run, w['id'], desk.send, overflow='keyboard')
            desk.send('key', 'Escape')
            wait(lambda: not window(), 'dismiss terms without accepting', 5)
            proc.wait(timeout=10)
            return
        assert 'about:blank' in w['title'], w
        if not w['active']:
            desk.send('mousemove', *point(w, 170, 220), 'click', 1)
            w = wait(lambda: v if (v := window()) and v['active'] else None, 'active Chrome')
        record['window'] = w
        desk.send('mousemove', *point(w, 170, 220))
        image = shot('active')
        colors = [(255, 95, 87), (254, 188, 46), (40, 200, 64)]
        centers = [point(w, x, 20) for x in (22, 42, 62)]
        counts = []
        for (x, y), rgb in zip(centers, colors):
            r = round(7*scale)
            patch = image.crop((x-r, y-r, x+r, y+r))
            counts.append(sum(n for n, pixel in patch.getcolors(4*r*r) if pixel == rgb))
        record.update(centers=centers, counts=counts, traffic_lights=min(counts) > 20*scale**2)
        print(name, w['geometry_offset'], counts, flush=True)

        if name == 'compat':
            assert record['traffic_lights']
            desk.send('mousemove', *centers[0])
            hover = shot('hover')
            record['hover_colors'] = [hover.getpixel(c) for c in centers]
            desk.send('key', 'Escape')
            time.sleep(.45)
            for _ in range(2):
                desk.send('mousemove', round(5*scale), round(480*scale), 'click', 1)
                time.sleep(.45)
                if not window()['active']:
                    break
            assert not window()['active'], 'desktop did not take focus'
            muted = shot('inactive')
            record['inactive_colors'] = [muted.getpixel(c) for c in centers]
            time.sleep(1)
            late = shot('inactive-late')
            record['inactive_late_colors'] = [late.getpixel(c) for c in centers]
            record['late_focus'] = window()['active']
            desk.send('mousemove', *point(w, 170, 220), 'click', 1)
            wait(lambda: window()['active'], 'focus Chrome', 3)
            desk.send('key', 'ctrl+t')
            wait(lambda: 'New Tab' in window()['title'], 'new tab', 5)
            shot('two-tabs')
            desk.send('mousemove', *point(w, 180, 20), 'click', 1)
            wait(lambda: 'about:blank' in window()['title'], 'first tab at button height', 4)
            desk.send('key', 'ctrl+Tab')
            wait(lambda: 'New Tab' in window()['title'], 'return to new tab', 4)
            desk.send('key', 'ctrl+w')
            wait(lambda: 'about:blank' in window()['title'], 'close second tab', 4)
            actions = record['actions'] = ['select first tab at y=20', 'switch and close second tab']

            def click(x):
                desk.send('mousemove', *point(window(), x, 20), 'sleep', .12, 'click', 1)

            for maximize in (True, False):
                click(62)
                wait(lambda: (v := window()) and v['maximized'] == maximize and not v['fullscreen'],
                     'toggle maximize', 5)
                action = 'maximized' if maximize else 'restored'
                actions.append(action)
                shot(action)
            click(42)
            wait(lambda: (v := window()) and v['minimized'], 'minimize', 5)
            activate_window(desk.control, desk.run, w['id'], desk.send, overflow='keyboard')
            wait(lambda: (v := window()) and v['active'] and not v['minimized'], 'restore from Dock')
            actions.extend(['minimize', 'Dock restore'])
            time.sleep(.25)
            click(22)
            wait(lambda: not any(v['id'] == w['id'] and v['mapped'] for v in desk.state()['windows']),
                 'close via red', 5)
            actions.append('close via red')
        else:
            desk.send('key', 'ctrl+w')
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)


def run_cases(run, home, cases, result, remote_2x=False):
    with SESSION['launch'](run, home, None, demo=False, extra_args=['--profile', 'release'], remote=remote_2x,
                           extra_env={'LUMA_EXPERIMENTAL_WAYLAND_SSD': '0'}) as (_, live), \
            ControlClient(live['runtime']) as control:
        remote = RemoteInput(live, run, control) if remote_2x else None
        digest = live['compositor_build']['sha256']
        assert result.setdefault('core_sha256', digest) == digest
        try:
            desk = SESSION['Desktop'](run, live, control, remote)
            if remote:
                runpy.run_path(str(ROOT/'scripts/verify-electron-window-frame.py'))['configure_scale'](desk, 2)
            result['output'] = desk.state()['outputs'][0]
            for case in cases:
                profile = case[0].split('-phase')[0]
                record = result[case[0]] = {'profile': profile}
                trial(desk, run.parent, home/profile, *case, record)
        finally:
            if remote:
                assert remote.close(control)['phase'] == 'fenced'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--remote-2x', action='store_true', help='use the RFB gateway at 2x')
    mode.add_argument('--round-trip', action='store_true', help='reuse profiles across three isolated desktops')
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='chrome-gtk-default-', dir=ROOT/'.local/verification'))
    print(root, flush=True)
    result = {'completed': False}
    try:
        with tempfile.TemporaryDirectory(prefix='luma-gtk-test-') as temp:
            home = Path(temp)
            result['version'] = subprocess.check_output([BROWSER, '--version'], env=dict(os.environ, HOME=temp),
                                                        text=True).strip()
            if args.round_trip:
                for phase, desktop in enumerate(('Luma', 'Luma:GNOME', 'Luma'), 1):
                    cases = [(f'baseline-phase{phase}', 'Luma', [], {}),
                             (f'switch-phase{phase}', desktop, [], {})]
                    run_cases(root/f'live-{phase}', home, cases, result)
            else:
                run_cases(root/'live', home, CASES, result, args.remote_2x)
        result['completed'] = True
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
