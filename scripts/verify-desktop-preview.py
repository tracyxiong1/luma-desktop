#!/usr/bin/env python3
"""Check the README preview in an isolated desktop."""
import argparse
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation_remote import RemoteInput
from profile_record import read_private_json
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--remote", action="store_true")
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='desktop-preview-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run = base/'session'
    with tempfile.TemporaryDirectory(dir=base) as home:
        with SESSION['launch'](run, Path(home), None, demo=False, remote=args.remote,
                               extra_args=['--desktop-preview']) as (_, session):
            assert session['session_profile'] is None
            config = run/'config/luma'
            appearance = read_private_json(config/'appearance.json', 4096)
            assert all(appearance[k] for k in ('translucent_menu_bar', 'translucent_dock',
                                                'translucent_popups', 'application_blur', 'dock_magnification'))
            pins = read_private_json(config/'dock-pins.json', 4096)['entries']
            assert pins[0] == 'org.luma.Files.desktop' and pins[-1] == 'org.luma.Settings.desktop'

            def ready():
                state = SESSION['read'](run/'shell-state.json')
                ui = state.get('switcher_ui', {})
                return (ui.get('dock_magnification') and
                        [row['desktop_id'] for row in ui['dock_buttons']] == pins and
                        not any(w['role'] == 'application' for w in state['state']['windows']))

            wait(ready, 'first-run Dock without demo windows')

            def painted(image):
                w, h = image.size
                bar = image.crop((0, 0, 120, 28)).convert('L')
                dock = image.crop((w//2-120, h-76, w//2+120, h-12)).convert('L')
                coast = image.crop((0, 28, w, h-82)).convert('L')
                if all(high-low > 100 for low, high in (area.getextrema() for area in (bar, dock, coast))):
                    return image

            if args.remote:
                strip = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control)
                    try:
                        size = remote.handshake
                        frame = wait(lambda: painted(strip(remote, 0, size['width'], size['height'])),
                                     'desktop visible over RFB')
                    finally:
                        remote.close(control)
            else:
                frame = wait(lambda: painted(capture(session['display'], session['xauthority'], None,
                                                     session['host_window'])), 'desktop visible locally')
            frame.save(base/'desktop.png')
            if not args.remote:
                with ControlClient(session['runtime']) as control:
                    desk = SESSION['Desktop'](run, session, control, None)
                    state = SESSION['read'](run/'shell-state.json')
                    dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
                    files = next(r for r in state['dock_applications'] if r['pin_id'] == pins[0])
                    button = next(b for b in state['switcher_ui']['dock_controls']
                                  if b['key'] == 'application:'+str(files['id']))
                    desk.click(dock, button['geometry'])
                    wait(lambda: (w := desk.window('org.luma.Files')) and w['active'], 'Files opens')
                    desk.send('mousemove', 20, 200)

                    def files_ui():
                        return SESSION['read'](run/'files-state.json').get('ui', {})

                    wait(lambda: files_ui().get('chrome', {}).get('height') == 52, 'unified Files title bar')

                    def controls_painted():
                        chrome = files_ui()['chrome']
                        window = desk.window('org.luma.Files')
                        image = capture(session['display'], session['xauthority'], None, session['host_window'])
                        inset = chrome['height'] // 2
                        for index, key in enumerate(('close', 'minimize', 'fullscreen')):
                            box = chrome[key]
                            cx = int(inset + 20 * index)
                            if not box['x'] < cx < box['x'] + box['width']:
                                return None
                            # Check the painted diameter, not just the larger input target.
                            for dx, dy in ((-4, 0), (4, 0), (0, -4), (0, 4)):
                                pixel = image.getpixel((window['x'] + cx + dx, window['y'] + int(inset) + dy))
                                rgb = bytes.fromhex(box['fill'][1:])
                                if max(abs(a-b) for a, b in zip(pixel, rgb)) > 25:
                                    return None
                        return image

                    wait(controls_painted, 'evenly inset window controls').save(base/'files.png')
                    window = desk.window('org.luma.Files')
                    resize = files_ui()['resizeFrame']
                    handle = next(h for h in resize['handles'] if h['name'] == 'right')
                    x, y = desk.hit_point(window, dict(x=resize['origin']['x'] + handle['x'],
                                                       y=resize['origin']['y'] + handle['y'],
                                                       width=handle['w'], height=handle['h']))
                    desk.send('mousemove', x, y, 'mousedown', 1)
                    try:
                        wait(lambda: control.request('metrics').get('pointer_resize_window') == window['id'],
                             'grab the Files resize handle')
                        for width in (939, 880, 879, 760):
                            desk.send('mousemove', x + width - resize['width'], y)
                            wait(lambda: files_ui()['resizeFrame']['width'] == width, f'{width}px toolbar')
                            ui = files_ui()
                            assert ui['unifiedToolbar'] and ui['singleToolbar'] == (width >= 880)
                            assert ui['chrome']['drag']['width'] >= 96
                            group = [ui['chrome']['fullscreen'], ui['sidebarButton'], ui['back'], ui['forward']]
                            assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(group, group[1:]))
                            assert group[-1]['x'] + group[-1]['width'] <= ui['listing']['x'] - 11
                        def medium_frame():
                            image = controls_painted()
                            if image is None:
                                return None
                            # The last presented frame can lag one resize behind the model.
                            y_mid = window['y'] + 200
                            edge = window['x'] + 760
                            if (min(image.getpixel((edge-12, y_mid))[:3]) > 230 and
                                    min(image.getpixel((edge+12, y_mid))[:3]) < 210):
                                return image
                        wait(medium_frame, '760px window edge and controls').save(base/'medium.png')
                        desk.send('mousemove', x + 700 - resize['width'], y)
                        wait(lambda: files_ui()['chrome']['height'] == 44,
                             'switch to compact toolbar')
                    finally:
                        desk.send('mouseup', 1)
                    wait(controls_painted, 'compact window controls').save(base/'compact.png')
                    desk.click(desk.window('org.luma.Files'), files_ui()['chrome']['close'])
                    wait(lambda: not desk.window('org.luma.Files'), 'compact close button dismisses Files')


if __name__ == '__main__':
    main()
