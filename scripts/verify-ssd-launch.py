#!/usr/bin/env python3
"""Exercise stock browser entries via the Luma Launcher and Dock on fresh displays."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import open_dock_options

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, directory, app, result, ssd):
    desktop_id = app+'.desktop'
    entry = Path('/usr/share/applications')/desktop_id
    result['entry_sha256'] = hashlib.sha256(entry.read_bytes()).hexdigest()
    result['exec'] = next(line for line in entry.read_text().splitlines() if line.startswith('Exec='))
    result['events'] = []
    query = 'chrome' if app == 'google-chrome' else 'chromium'

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def ui():
        return shell()['switcher_ui']

    def row():
        return next((r for r in shell()['dock_applications'] if r.get('pin_id') == desktop_id), None)

    def icon(item):
        button = next(b for b in ui()['dock_buttons'] if b['key'] == 'application:'+str(item['id']))
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        return desk.hit_point(dock, button['geometry'])

    def pin():
        item = wait(lambda: r if (r := row()) and r['can_pin'] and not r['pinned'] else None, 'pinnable app')
        def menu():
            return next((m for m in ui()['window_menus'] if m['visible'] and m['native_focused']
                         and m['dock_id'] == item['id']), {})
        desk.send('mousemove', *icon(item), 'click', 3)
        opened = wait(lambda: m if (m := menu()).get('page') == 'main' and m['items'][0]['focused']
                      else None, 'running menu')
        options = open_dock_options(desk, menu, opened)
        result['pin_action'] = options['pin_action']['name']
        desk.send('key', 'Return')
        wait(lambda: not menu() and any(r.get('pin_id') == desktop_id and r['pinned']
                                      for r in shell()['dock_applications']), 'saved pin')

    def mapped():
        return [w for w in desk.state()['windows'] if w['role'] == 'application' and w['mapped']
                and w['buffer'] and w['launch_instance_generation']]

    def note(stage, exclude=None):
        def active():
            return next((w for w in mapped() if w['active'] and w['id'] != exclude and w['title']
                         and not w['layout_pending']), None)
        wait(active, stage+' mapped', 18)
        time.sleep(.6)
        window = wait(active, stage+' settled')
        event = {k: window[k] for k in ('id', 'title', 'backend', 'app_id', 'pid', 'launch_instance_generation',
                                        'width', 'height', 'x', 'y', 'parent', 'modal_hint')}
        binary = Path('/proc', str(window['pid']), 'exe').resolve(strict=True)
        event.update(stage=stage, executable=str(binary), ssd_height=window.get('ssd_height'),
                     window_count=len(mapped()))
        argv = Path('/proc', str(window['pid']), 'cmdline').read_bytes().split(b'\0')
        event['switches'] = [v.decode().split('=')[0] for v in argv if v.startswith(b'--')]
        result['events'].append(event)
        print(app, stage, window['title'], window['backend'], event['ssd_height'], flush=True)
        live = desk.session
        image = capture(live['display'], live['xauthority'], None, live['host_window']).convert('RGB')
        image.save(directory/f'{app}-{stage}.png')
        if 'Terms of Service' in window['title']:
            # Compare the system button row at the same nominal positions in both groups.
            assert window.get('ssd_height', 0) == (38 if ssd else 0)
            y = window['y'] - window.get('ssd_height', 0) + 19
            event['samples'] = [image.getpixel((window['x'] + x, y)) for x in (22, 42, 62)]
            if ssd:
                red, yellow, green = event['samples']
                assert red[0] > 220 > red[1] and yellow[0] > 220 and yellow[2] < 90 and green[1] > green[0] + 80
        elif app == 'chromium':
            assert window['app_id'] == 'chromium' and not window.get('ssd_height')
        assert ('ssd_height' in window) == ssd
        assert window['backend'] == 'wayland'
        if app == 'google-chrome':
            assert binary == Path('/opt/google/chrome/chrome').resolve(strict=True)
            assert not event['switches'], event
        else:
            assert binary == Path('/usr/lib/chromium/chromium').resolve(strict=True)
        assert not (desk.run/'data/applications'/desktop_id).exists()
        return window

    desk.request_app(desktop_id, query=query)
    first = note('launcher')
    pin()
    if first['app_id'] == app:
        desk.send('key', 'ctrl+w')
    else:
        assert app == 'google-chrome' and 'Terms of Service' in first['title']
        desk.send('key', 'Escape')
    wait(lambda: not mapped(), 'no browser window remains')
    stopped = wait(lambda: r if (r := row()) and r['pinned'] and r['launch_state'] == 'stopped' else None,
                   'only the saved launcher remains', 10)
    time.sleep(.3)
    desk.send('mousemove', *icon(stopped), 'click', 1)
    second = note('dock')
    assert first['launch_instance_generation'] != second['launch_instance_generation']
    assert first['pid'] != second['pid']
    desk.request_app(desktop_id, query=query)
    current = note('warm')
    assert current['id'] == second['id'] and current['pid'] == second['pid'] and len(mapped()) == 1
    if current['app_id'] == app:
        desk.send('key', 'ctrl+n')
        extra = note('new-window', exclude=current['id'])
        assert extra['pid'] == current['pid'] and len(mapped()) == 2
        desk.send('key', 'ctrl+w')
        wait(lambda: [w['id'] for w in mapped()] == [current['id']], 'only the original window remains')
        desk.send('key', 'ctrl+w')
    else:
        assert 'Terms of Service' in current['title']
        desk.send('key', 'Escape')
    wait(lambda: not mapped(), 'browser windows closed', 10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ssd', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'
    base.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='ssd-launch-', dir=base))
    print(directory, flush=True)
    result = {'passed': False, 'ssd': args.ssd, 'input': 'XTEST'}
    try:
        with tempfile.TemporaryDirectory(prefix='luma-ssd-launch-') as tmp:
            for app in ('google-chrome', 'chromium'):
                home = Path(tmp)/app
                home.mkdir(mode=0o700)
                run = directory/(app+'-live')
                env = {'CHROME_CONFIG_HOME': str(home/'config'), 'CHROME_USER_DATA_DIR': str(home/'chrome'),
                       'LANG': 'C.UTF-8', 'LUMA_EXPERIMENTAL_WAYLAND_SSD': '1' if args.ssd else '0'}
                with SESSION['launch'](run, home, None, demo=False, extra_args=['--profile', 'debug'],
                                       extra_env=env) as (_, live), ControlClient(live['runtime']) as control:
                    desk = SESSION['Desktop'](run, live, control)
                    digest = live['compositor_build']['sha256']
                    assert result.setdefault('core_sha256', digest) == digest
                    version = subprocess.check_output(['/usr/bin/'+app, '--version'], timeout=5, text=True).strip()
                    report = result[app] = {'version': version, 'output': desk.state()['outputs'][0]}
                    exercise(desk, directory, app, report, args.ssd)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        (directory/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
