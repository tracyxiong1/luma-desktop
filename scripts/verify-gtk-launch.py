#!/usr/bin/env python3
"""Check session GTK defaults through the installed browser entry and a pinned Dock icon."""
import argparse
import base64
import configparser
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time

from PIL import Image

from application_environment import proxy_environment
from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = runpy.run_path(str(ROOT / 'scripts/verify-ssd-launch.py'))
SESSION = LAUNCH['SESSION']
COLORS = [(255, 95, 87), (254, 188, 46), (40, 200, 64)]


class BrowserDesktop(SESSION['Desktop']):
    """Attach the original Shell row to each live window observed by the shared exercise."""

    def state(self):
        state = super().state()
        for w in state['windows']:
            if w['role'] != 'application' or not w['active'] or not w['mapped'] or not w['buffer']:
                continue
            shell = SESSION['read'](self.run/'shell-state.json')
            rows = shell.get('dock_applications', [])
            row = next((item for item in rows if w['id'] in item['window_ids']), None)
            if row:
                sample = {key: row.get(key) for key in ('desktop_id', 'pin_id', 'pinned', 'name', 'icon_url',
                                                         'identity_source', 'window_ids')}
                sample['pinned_ids'] = [r['pin_id'] for r in rows if r['pinned']]
                self.icons[w['id']] = sample
        return state


def gtk_settings(env):
    defaults = Path(env['XDG_CONFIG_DIRS'].split(':')[0])
    gtk = configparser.ConfigParser()
    gtk.read(defaults/'gtk-3.0/settings.ini')
    # Record only variable names. Proxy URLs may include private credentials.
    return dict(desktop=env['XDG_CURRENT_DESKTOP'], session=env['XDG_SESSION_TYPE'],
                proxy_keys=sorted(key for key in proxy_environment(env) if key in env),
                trial_flag_inherited='LUMA_EXPERIMENTAL_BROWSER_GTK' in env,
                gtk_theme=env.get('GTK_THEME'), backend=env.get('GDK_BACKEND'),
                luma_theme_search=str(ROOT / 'ui/gtk') in env['XDG_DATA_DIRS'].split(':'),
                theme=gtk.get('Settings', 'gtk-theme-name'),
                layout=gtk.get('Settings', 'gtk-decoration-layout'))


def measure(image, window):
    x, y = window['x'], window['y']
    pixels = image.crop((x, y, x+102, y+40)).convert('RGB')
    counts, centers = [], []
    for rgb in COLORS:
        points = [(i, j) for i in range(102) for j in range(40) if pixels.getpixel((i, j)) == rgb]
        counts.append(len(points))
        if len(points) >= 40:
            centers.append([(min(axis)+max(axis)+1)//2 for axis in zip(*points)])
    return {'fill_pixels': counts, 'centers': centers,
            'traffic_lights': centers == [[22, 20], [42, 20], [62, 20]]}


def probe_environment(desk, directory):
    # Sample the actual launch service through a separate Luma-owned fixture,
    # without wrapping either installed browser command.
    desktop_id = 'org.luma.GtkSettingsProbe.desktop'
    output = directory/'settings.json'
    install_fixture_entry(desk.run/'data', desktop_id, 'Gtk Settings Probe',
                          [sys.executable, '-B', str(Path(__file__).resolve()), '--probe', str(output)], visible=True)
    desk.request_app(desktop_id)
    wait(output.is_file, 'launcher environment probe ran')
    return json.loads(output.read_text())


def compare(desk, directory, home, result):
    # Independent diagnostic entry, leaving the installed launcher and its profile intact.
    desktop_id = 'org.luma.GtkBrowserProbe.desktop'
    install_fixture_entry(desk.run/'data', desktop_id, 'Gtk Browser Probe',
                          ['/usr/bin/env', 'XDG_CURRENT_DESKTOP=Luma:GNOME',
                           'CHROME_USER_DATA_DIR='+str(home/'diagnostic'), '/usr/bin/chromium'], visible=True)
    desk.request_app(desktop_id)
    w = wait(lambda: w if (w := desk.window('chromium')) and w['active'] else None, 'active comparison', 18)
    time.sleep(.8)
    live = desk.session
    image = capture(live['display'], live['xauthority'], directory/'comparison.png', live['host_window'])
    result['comparison'] = dict(desktop='Luma:GNOME', backend=w['backend'], **measure(image, w))
    desk.send('key', 'ctrl+w')
    wait(lambda: not desk.window('chromium'), 'comparison closed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', action='store_true', help='check Google Chrome first-run UI and cancel it')
    parser.add_argument('--trial', action='store_true', help='enable only the Luma system-browser GTK trial')
    parser.add_argument('--compare', action='store_true', help='separate Luma:GNOME diagnostic for Chromium')
    parser.add_argument('--probe', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.probe:
        pending = args.probe.with_suffix('.pending')
        with pending.open('x') as out:
            json.dump(gtk_settings(os.environ), out)
        pending.rename(args.probe)
        return
    if (args.chrome or args.trial) and args.compare:
        parser.error('desktop-name comparison uses Chromium only')
    app = 'google-chrome' if args.chrome else 'chromium'
    base = ROOT/'.local/verification'
    base.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='gtk-launch-', dir=base))
    print(directory, flush=True)
    desktop_id = app+'.desktop'
    service = ROOT/'scripts/application_service.py'
    result = dict(completed=False, app=app, trial=args.trial,
                  application_service_sha256=hashlib.sha256(service.read_bytes()).hexdigest())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-gtk-launch-') as tmp:
            home = Path(tmp)
            run = directory/'live'
            env = dict(CHROME_CONFIG_HOME=str(home/'config'), CHROME_USER_DATA_DIR=str(home/'chrome'),
                       LANG='C.UTF-8', LUMA_EXPERIMENTAL_WAYLAND_SSD='0',
                       LUMA_EXPERIMENTAL_BROWSER_GTK='1' if args.trial else '0')
            if args.compare:
                env['XDG_CURRENT_DESKTOP'] = 'Luma:GNOME'
                result['session_parent_desktop'] = env['XDG_CURRENT_DESKTOP']
            with SESSION['launch'](run, home, None, demo=False, extra_args=['--profile', 'release'],
                                   extra_env=env) as (_, live), ControlClient(live['runtime']) as control:
                desk = BrowserDesktop(run, live, control)
                desk.icons = {}
                result['core_sha256'] = live['compositor_build']['sha256']
                result['version'] = subprocess.check_output(['/usr/bin/'+app, '--version'], text=True, timeout=5,
                    env=dict(env, HOME=tmp, PATH=os.environ['PATH'])).strip()
                LAUNCH['exercise'](desk, directory, app, result, False)
                result['launcher_probe'] = probe_environment(desk, directory)
                assert result['launcher_probe']['desktop'] == 'Luma'
                assert not result['launcher_probe']['trial_flag_inherited']
                assert result['launcher_probe']['proxy_keys'] == sorted(proxy_environment(os.environ))
                icon_key = base64.urlsafe_b64encode(app.encode()).decode().rstrip('=')
                for event in result['events']:
                    with Image.open(directory/f"{app}-{event['stage']}.png") as image:
                        event.update(measure(image, event))
                    # Warm launches share a window and may acquire more tabs/windows.
                    icon = event['last_dock_row_for_window'] = desk.icons[event['id']]
                    assert icon['icon_url'] == 'image://application-icons/'+icon_key, icon
                    assert not event['switches'], event
                    if event['stage'] != 'launcher':
                        assert icon['pinned_ids'].count(desktop_id) == 1, icon
                    if 'Terms of Service' in event['title']:
                        assert icon['name'] == 'Google Chrome' and icon['identity_source'] == 'window'
                        assert event['centers'] and len(event['centers']) == 1 and event['fill_pixels'][0] >= 40
                    else:
                        assert icon['desktop_id'] == desktop_id
                        assert event['traffic_lights'] == args.trial, event
                if args.compare:
                    compare(desk, directory, home, result)
                    assert result['comparison']['traffic_lights']
        result['completed'] = True
    finally:
        (directory/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
