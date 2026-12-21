#!/usr/bin/env python3
"""Exercise consecutive native Desktop popups, including their first keystroke."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from PIL import Image

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
DOCK = runpy.run_path(str(ROOT/'scripts/verify-dock-defaults.py'))
SESSION = DOCK['SESSION']


def exercise(desk, result, sort=False):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def bounds():
        return desk.control.request('metrics').get('shell_popup_geometry')

    def selected():
        state = shell()
        ui = state['switcher_ui']
        action = ui['catalog_actions']
        return dict(visible=state['catalog_popup_visible'], native=ui['catalog_popup_native_focused'],
                    header=state['top_panel']['selected_menu'], opening=action.get('opening'),
                    focused=action.get('result_focused'), command=action.get('result_desktop_id'))

    title = wait(lambda: box if (box := shell().get('top_panel', {}).get('desktop_title', {})).get('visible')
                 and box['width'] > 0 else None, 'Desktop title')
    output = desk.state()['outputs'][0]
    scale = output['scale']
    if not desk.remote:
        for width in (320, 432, 600, output['width']):
            height = output['height'] if width == output['width'] else 480
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
            wait(lambda: shell()['top_panel']['width'] == width, 'panel reflow')
        title = shell()['top_panel']['desktop_title']
    if sort:
        view = shell()['top_panel']['view_button']
        assert view['visible'], view
        def focused(target):
            row = selected()
            return row['native'] and row['focused'] and row['command'] == target
        def open_view():
            desk.send('mousemove', round((view['x'] + view['width']/2)*scale), 0, 'click', 1)
        open_view()
        wait(lambda: focused('system:desktop_items.show'), 'View opens', 5)
        desk.send('key', 'Return')
        wait(lambda: not shell()['catalog_popup_visible'] and not bounds(), 'show desktop items', 5)
        for index in range(12):
            order = 'modified' if index % 2 == 0 else 'name'
            sample = dict(cycle=index+1, order=order)
            result['cycles'].append(sample)
            open_view()
            wait(lambda: focused('system:desktop_items.hide'), 'View opens', 5)
            desk.send('key', 'Home', 'Down', 'Down', 'Right')
            wait(lambda: focused('system:desktop_order.name') and (bounds() or {}).get('width') == 480,
                 'Sort By expands', 5)
            if index < 4:
                box = bounds()
                def move(x, y):
                    desk.send('mousemove', round((box['x']+x)*scale), round((box['y']+y)*scale))
                # Cross the Settings row en route to File Extension.
                move(120, 80)
                move(205, 124)
                if index == 2:
                    # A diagonal path can include a vertical sample between horizontal steps.
                    move(205, 126)
                    move(209, 127)
                elif index == 3:
                    move(170, 124)
                if index in (0, 2):
                    move(300, 158)
                    wait(lambda: focused('system:desktop_order.extension'), 'diagonal entry into File Extension', 3)
                    DOCK['snapshot'](desk, desk.run.parent/('sort-diagonal.png' if index == 0 else 'sort-stepped.png'))
                else:
                    wait(lambda: focused('org.luma.Settings.desktop') and (bounds() or {}).get('width') == 240,
                         'pausing over Settings closes the child menu', 3)
                    desk.send('key', 'Up', 'Right')
                    wait(lambda: focused('system:desktop_order.name'), 'return to Sort By', 5)
            desk.send('key', 'Left')
            wait(lambda: focused('submenu:order'), 'return to View', 5)
            desk.send('key', 'Right')
            wait(lambda: focused('system:desktop_order.name'), 'reopen Sort By', 5)
            if order == 'modified':
                desk.send('key', 'Down')
            wait(lambda: focused('system:desktop_order.'+order), 'select '+order, 5)
            sample['before'] = selected()
            sample['bounds'] = bounds()
            if index == 0:
                path = desk.run.parent/'sort-reopened.png'
                def painted():
                    box = bounds()
                    if not box or box['width'] != 480:
                        return False
                    DOCK['snapshot'](desk, path)
                    with Image.open(path) as frame:
                        def selected_at(x, y):
                            r, _, b = frame.getpixel((round((box['x']+x)*scale),
                                                      round((box['y']+y)*scale)))[:3]
                            return b-r > 100
                        return selected_at(185, 80) and selected_at(425, 106) and not selected_at(425, 80)
                wait(painted, 'Sort By and Date Modified both paint after reopening', 5)
            desk.send('keydown', 'Return')
            try:
                wait(lambda: (bounds() or {}).get('width') == 480, 'reopened menu reaches full width', 5)
            finally:
                desk.send('keyup', 'Return')
            wait(lambda: not shell()['catalog_popup_visible'] and not bounds(), 'apply '+order, 5)
            last = shell()['system_actions']['last']
            assert last['consumed'] and last['action'] == dict(type='desktop_order', order=order), last
            print(index+1, order, sample['bounds'], flush=True)
        return
    items_shown = False
    calendar_shown = False
    openings = set()
    for index in range(20):
        sample = {'cycle': index+1}
        result['cycles'].append(sample)
        desk.send('mousemove', round((title['x'] + title['width']/2)*scale), 0, 'click', 1)
        wait(lambda: (box := bounds()) and box['height'] == 125, 'mapped Desktop popup', 5)
        first = wait(lambda: s if (s := selected())['visible'] and s['opening']
                     and s['opening'] not in openings and s['focused']
                     and s['command'] == 'system:desktop.show' else None, 'new opening selects Show Desktop', 5)
        sample['first'] = first
        # Distinguish a transient publication before keyboard enter from a
        # stale focus report. Probe the actual keyboard even after a timeout.
        if index % 2:
            # Send keys as soon as the first command appears.
            sample['native_before_input'] = None
        else:
            try:
                wait(lambda: selected()['native'], 'native focus before input', 1)
                sample['native_before_input'] = True
            except AssertionError:
                sample['native_before_input'] = False
                path = desk.run.parent / f'stale-focus-{index+1}.json'
                path.write_bytes((desk.run / 'shell-state.json').read_bytes())
        openings.add(first['opening'])
        assert first['header'] == 'desktop'
        kind = 'calendar' if index % 5 in (2, 4) else 'items'
        visible = calendar_shown if kind == 'calendar' else items_shown
        command = 'system:desktop_' + kind + ('.hide' if visible else '.show')
        desk.send('key', 'Home', *(['Down'] * (2 if kind == 'calendar' else 1)))
        second = wait(lambda: s if (s := selected())['command'] == command
                      and s['focused'] else None, 'Down reaches '+command, 5)
        sample['second'] = second
        assert second['opening'] == first['opening'] and second['native'], second
        if index % 5 == 0:
            desk.send('key', 'Escape')
        else:
            desk.send('key', 'Return')
            preference = Path(desk.session['session_profile'])/'config'/('show-desktop-'+kind)
            wait(lambda: preference.is_file() and preference.read_text().strip() == str(int(not visible)),
                 'saved '+command)
            if kind == 'calendar':
                calendar_shown = not visible
            else:
                items_shown = not visible
        wait(lambda: not shell()['catalog_popup_visible'] and not bounds(), 'popup dismissed', 5)
        print(index+1, first['native'], sample['native_before_input'], second['native'], flush=True)
    assert all(c['native_before_input'] is not False for c in result['cycles']), 'stale focus before first key'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--sort', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='desktop-reopen-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, cycles=[], headless=args.headless, sort=args.sort)
    run = base/'session'
    flags = ['--profile', 'release'] + (['--headless'] if args.headless else [])
    try:
        with tempfile.TemporaryDirectory(dir=base) as private:
            home = Path(private)/'home'
            home.mkdir(mode=0o700)
            (home/'Desktop'/'Sample folder').mkdir(parents=True)
            with SESSION['launch'](run, home, Path(private)/'profile', demo=False, remote=args.headless,
                                   extra_args=flags, extra_env={'LC_ALL': 'zh_CN.UTF-8'}) as (_, session), \
                    ControlClient(session['runtime']) as control:
                result['compositor'] = session['compositor_build']
                remote = RemoteInput(session, run, control) if args.headless else None
                desk = SESSION['Desktop'](run, session, control, remote)
                try:
                    exercise(desk, result, args.sort)
                except Exception as exc:
                    result['error'] = str(exc)
                    result['metrics'] = control.request('metrics')
                    (base/'failure.json').write_bytes((run/'shell-state.json').read_bytes())
                    DOCK['snapshot'](desk, base/'failure.png')
                    raise
                finally:
                    if remote:
                        remote.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
