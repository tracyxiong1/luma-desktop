"""Keep the running mark inside the focused pin as bottom glass changes height."""
from pathlib import Path
import runpy
import tempfile

from PIL import Image

from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from validation import paused_process, wait
from validation_dock import bottom_dock_width

defaults = runpy.run_path(str(Path(__file__).with_name('verify-dock-defaults.py')))
session = defaults['SESSION']


def check_pending_resize(desk, base, *, click_trash=False):
    # Hold only this test's Shell so the first frame is observable on fast hosts.
    with paused_process(desk.session['shell_pid']):
        desk.send('windowsize', '--sync', desk.session['host_window'], 480, 520)

        def fitted():
            state = desk.state()
            if state['outputs'][0]['width'] != 480:
                return False
            dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock')
            fit = dock.get('presentation')
            if not fit or dock['buffer']['width'] != 642:
                return False
            assert abs(fit['width'] - 448) < 0.01 and abs(fit['x'] - 16) < 0.01, fit
            assert abs(fit['scale'] - 448/642) < 0.001, fit
            path = base/('pending-click.png' if click_trash else 'pending-480.png')
            defaults['snapshot'](desk, path)
            with Image.open(path) as frame:
                if frame.size != (480, 520):
                    return False
                # The old row's Files and Trash must both fit inside the new margins.
                y = round(fit['y'] + fit['height']/2)
                files = frame.crop((31, y-14, 55, y+14)).convert('RGB')
                trash = frame.crop((426, y-14, 450, y+14)).convert('RGB')
                blue = sum(b-r > 100 for r, _, b in files.get_flattened_data())
                silver = sum(max(rgb)-min(rgb) < 45 and min(rgb) > 145
                             for rgb in trash.get_flattened_data())
                return blue > 200 and silver > 400

        wait(fitted, 'pending Dock frame fits both end icons', 3)
        if click_trash:
            # Aim at the visible bin, without using the compositor's hit-test transform.
            desk.send('mousemove', 438, 478, 'click', 1)

    def committed():
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        return dock['buffer']['width'] == 448 and not dock.get('presentation')

    wait(committed, 'new Dock buffer replaces the temporary fit')
    print('pending resize passed', flush=True)


def exercise(desk, base, profile):
    def ui():
        return session['read'](desk.run/'shell-state.json')['switcher_ui']

    desk.open_app('Files', 'org.luma.Files')
    desk.send('mousemove', 120, 100, 'key', 'Super_L+F6')
    wait(lambda: ui()['dock_focus'] == 'launcher', 'keyboard enters Dock')
    for _ in ui()['dock_controls']:
        previous = ui()['dock_focus']
        desk.send('key', 'Tab')
        focus = wait(lambda: key if (key := ui()['dock_focus']) and key != previous else None, 'next control')
        if focus.startswith('application:'):
            break
    wallpaper = runpy.run_path(str(Path(__file__).with_name('verify-menu-bar-material.py')))['wallpaper']
    sizes = (1280, 600, 520, 519, 480, 410, 360, 320, 480, 520)
    preference = profile/'config/luma/appearance.json'
    cases = [('light', None, width) for width in sizes]
    for scheme in ('light', 'dark'):
        for level in (255, 8):
            cases.extend((scheme, level, width) for width in (1280, 480, 320))
    current_scheme, current_level = 'light', None
    for step, (scheme, level, width) in enumerate(cases):
        if current_scheme != scheme:
            write_private_json(preference, dict(read_private_json(preference, 4096), scheme=scheme))
            current_scheme = scheme
        if current_level != level:
            wallpaper(profile/'config/wallpaper.png', (level,)*3, (level,)*3)
            current_level = level
        desk.send('windowsize', '--sync', desk.session['host_window'], width, 520)

        def painted():
            state = desk.state()
            output = state['outputs'][0]
            if (output['width'], output['height']) != (width, 520):
                return False
            dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock')
            # The host can resize a frame before the Dock commits its new buffer.
            expected = bottom_dock_width(state, width)
            if (dock['width'] != expected or not dock.get('buffer') or dock['buffer']['width'] != expected
                    or dock['height'] != state['dock_bottom_thickness']):
                return False
            view = ui()
            pin = view['dock_buttons'][0]
            mark = pin['status_mark']
            if (view['dock_focus'] != pin['key'] or mark['kind'] != 'running'
                    or view['dock_width'] != dock['width'] or view['dock_height'] != dock['height']):
                return False
            button, dot = pin['geometry'], mark['geometry']
            bottom = round(dock['y'] + button['y'] + button['height'])
            cx = round(dock['x'] + dot['x'] + dot['width']/2)
            cy = int(dock['y'] + dot['y'] + dot['height']/2)
            if bottom - cy < 7:
                return False
            path = base/f'focus-{step}-{width}.png'
            defaults['snapshot'](desk, path)
            with Image.open(path) as frame:
                if frame.size != (width, 520) or not 0 <= cx < width or not 0 <= cy < bottom <= 520:
                    return False
                if level is not None and frame.getpixel((1, 518))[:3] != (level,)*3:
                    return False
                # The glass indicator keeps white ink, but the inner focus stroke follows the theme.
                column = [min(frame.getpixel((cx, y))[:3]) for y in range(cy, bottom)]
                inner, outer = column[-4], column[-3]
                if not (inner > 210 and outer < 60 if scheme == 'light' else inner < 60 and outer > 120):
                    return False
                row = [min(frame.getpixel((x, cy))[:3]) for x in range(cx-4, cx+5)]
                return (min(row[3:5]) > 210 and min(row[:3]) < 155 and min(row[6:]) < 155
                        and column[0] > 210 and min(column[2:-4]) < 155)

        wait(painted, f'{width}px Files running mark clears the keyboard focus ring')
        print(scheme, level, width, 'passed', flush=True)
        if step == 0:
            check_pending_resize(desk, base)

    desk.send('key', 'Escape')
    desk.send('windowsize', '--sync', desk.session['host_window'], 1280, 520)
    wait(lambda: ui()['dock_width'] == 642 and not desk.state()['dock_keyboard']['active'],
         'restore wide Dock before the pointer check')
    files = desk.window('org.luma.Files')
    assert files['can_open_files_trash'] and not files['showing_trash']
    check_pending_resize(desk, base, click_trash=True)

    def trash_active():
        windows = desk.state()['windows']
        return (any(w['id'] == files['id'] and not w['showing_trash'] for w in windows)
                and any(w['app_id'] == 'org.luma.Files' and w['showing_trash'] and w['active']
                        for w in windows))

    wait(trash_active, 'projected Trash opens its own window and preserves the original folder')
    receipt = session['read'](desk.run/'shell-state.json')['dock_actions']['last']
    assert receipt['actor'] == 'input' and receipt['status'] == 'accepted' and receipt['consumed'], receipt
    assert receipt['window'] == str(files['id']) and not receipt['replayed'], receipt

    def empty_trash():
        view = (session['read'](desk.run/'files-state-2.json') or {}).get('ui', {})
        if not view.get('trashVisible') or view.get('trashStatus') != 'Trash is empty':
            return False
        path = base/'trash-open.png'
        defaults['snapshot'](desk, path)
        with Image.open(path) as frame:
            # The silver bin is centered in the empty panel above the status.
            patch = frame.crop((210, 160, 270, 275)).convert('L')
            return sum(patch.histogram()[140:]) > 400

    wait(empty_trash, 'the empty Trash illustration is painted')
    print('pending click passed', flush=True)


def main():
    directory = defaults['ROOT']/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(dir=directory, prefix='dock-running-focus-'))
    print(base, flush=True)
    with tempfile.TemporaryDirectory(dir=base) as private:
        home = Path(private)/'home'
        home.mkdir(mode=0o700)
        run = base/'live'
        with session['launch'](run, home, Path(private)/'profile', demo=False, remote=False,
                               extra_args=['--profile', 'release']) as (_, info):
            with ControlClient(info['runtime']) as control:
                exercise(session['Desktop'](run, info, control, None), base, Path(private)/'profile')


if __name__ == '__main__':
    main()
