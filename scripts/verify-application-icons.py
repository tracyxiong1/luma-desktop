#!/usr/bin/env python3
"""Render built-in, desktop-theme and absolute-path icons through real session UI."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from PIL import Image, ImageChops

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PROBE_ID = 'org.luma.LauncherProbe'
PROBE_ENTRY = PROBE_ID + '.desktop'
ABSOLUTE_COLOR = (183, 11, 114)
THEME_COLOR = (11, 181, 119)
FALLBACK_COLOR = (85, 95, 119)
DOCUMENT_COLOR = (247, 249, 253)


def color_bounds(image, color, tolerance=0):
    delta = ImageChops.difference(image, Image.new('RGB', image.size, color))
    red, green, blue = delta.split()
    matches = ImageChops.lighter(red, ImageChops.lighter(green, blue)).point(lambda value: 0 if value > tolerance else 255)
    return matches.getbbox()


def exercise(desk, external, record):
    run, session, send = desk.run, desk.session, desk.send
    desktop_path = run/'data/applications'/PROBE_ENTRY

    def shell():
        return HELPERS['read'](run/'shell-state.json')

    def snapshot(name):
        return capture(session['display'], session['xauthority'], run/f'{name}.png', session['host_window'])

    def find_pixels(label, color, *, minimum=1, crop=None, tolerance=0):
        def pixels():
            picture = snapshot(label)
            bounds = color_bounds(picture.crop(crop) if crop else picture, color, tolerance)
            return bounds if bounds and min(bounds[2]-bounds[0], bounds[3]-bounds[1]) >= minimum else None

        return wait(pixels, f'visible {label} pixels')

    def find_folder(label, minimum, crop=None):
        # The front flap fades from cyan to blue. Require both bands on the
        # same axis, with enough vertical separation to rule out a flat tile.
        def rendered():
            picture = snapshot(label)
            area = picture.crop(crop) if crop else picture
            top = color_bounds(area, (126, 214, 255), tolerance=10)
            bottom = color_bounds(area, (58, 159, 243), tolerance=10)
            if not top or not bottom:
                return
            width = min(top[2], bottom[2]) - max(top[0], bottom[0])
            return width >= minimum and bottom[3] - top[1] >= 12

        wait(rendered, f'visible {label} folder gradient')

    def open_launcher(query=''):
        ui = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'), 'live Launcher')
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock' and w['mapped'])
        desk.click(dock, ui)
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'actual Launcher focus')
        send('key', 'ctrl+a', 'BackSpace')
        if query:
            send('type', '--clearmodifiers', '--', query)
        wait(lambda: shell().get('catalog_query') == query, 'query committed')

    def install(icon):
        footer = install_fixture_entry(run/'fixtures', PROBE_ENTRY, 'Icon Integration Probe',
            [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py', 'icons'],
            visible=True, app_ids=[PROBE_ID], icon=icon)
        temporary = desktop_path.with_suffix('.tmp')
        temporary.write_bytes(footer.read_bytes())
        temporary.replace(desktop_path)

    def catalog_row(icon):
        def ready():
            return next((row for row in shell().get('filtered_catalog', []) if row['desktop_id'] == PROBE_ENTRY
                         and row.get('icon') == str(icon)), None)

        return wait(ready, 'original visible application gets the updated icon declaration')

    def dock_icon(label, icon_color):
        output = desk.state()['outputs'][0]
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock' and w['mapped'])
        target = wait(lambda: next((row for row in shell()['switcher_ui']['dock_buttons']
                                   if row['desktop_id'] == PROBE_ENTRY), None), 'actual original Dock button')
        g = target['geometry']
        x = g['x'] + dock['x']
        y = g['y'] + dock['y']
        scale = output['scale']
        box = tuple(round(value * scale) for value in (x, y, x+g['width'], y+g['height']))
        return find_pixels(label, icon_color, minimum=20, crop=box)

    # Shell startup can precede the first application map. Wait until there
    # is a visible window to hide before exercising Show Desktop.
    wait(lambda: any(w['pid'] == session['demo_pid'] and w['mapped'] and w['visible'] and w['buffer']
                     for w in desk.state()['windows']), 'Notes mapped for Show Desktop')
    (run/'config/show-desktop-items').write_text('1\n')
    send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
    wait(lambda: desk.state()['workspaces']['desktop_shown'], 'real Show Desktop')
    def desktop_icon(name):
        row = wait(lambda: next((r for r in shell().get('desktop_items_ui', {}).get('rows', [])
                                 if r['name'] == name), None), name+' desktop tile')
        center, y = row['x'] + row['width']/2, row['y']
        return tuple(round(v) for v in (center-25, y+7, center+25, y+57))

    find_folder('desktop-folder', minimum=39, crop=desktop_icon('Sample Folder'))
    find_pixels('desktop-document', DOCUMENT_COLOR, tolerance=2, minimum=10, crop=desktop_icon('Sample.txt'))
    record('the desktop renders the shared folder and document artwork')
    send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
    wait(lambda: not desk.state()['workspaces']['desktop_shown'], 'back to ordinary workspace')

    open_launcher()
    expected = {'Files': 'Files', 'Notes': 'Luma Notes', 'Terminal': 'Luma Terminal',
                'Settings': 'System Settings'}

    def builtin_icons(grid=False):
        state = shell()
        rows = state['filtered_catalog']
        first = state['switcher_ui']['catalog_actions'].get('result_popup_geometry')
        popup = desk.control.request('metrics').get('shell_popup_geometry')
        if not first or not popup or len(rows) < len(expected):
            return False
        # Sample only the icon column of each row. The same artwork can be
        # present in the Dock behind the popup.
        columns = state['switcher_ui']['catalog_actions']['grid_columns']
        if bool(columns) != grid:
            return False
        picture = snapshot('launcher-grid' if grid else 'launcher-builtins')
        left = round(popup['x'] + first['x'] + 6)
        top = round(popup['y'] + first['y'] + (first['height'] - 36)/2)
        stride = round(first['height']) + gap
        counts = {}
        for index, row in enumerate(rows):
            name = row.get('artwork')
            if not name:
                continue
            if row['name'] != expected[name]:
                return False
            if grid:
                x = round(popup['x'] + first['x'] + (index % columns)*(first['width'] + gap)
                          + (first['width'] - 48)/2)
                y = round(popup['y'] + first['y'] + 10 + (index // columns)*stride)
                icon = picture.crop((x, y, x+48, y+48)).convert('RGB')
            else:
                y = top + index * stride
                icon = picture.crop((left, y, left+36, y+36)).convert('RGB')
            if name == 'Terminal':
                # The recessed metal bezel and upper reflection are not screen
                # pixels. Check the two strokes and cursor inside the display.
                display = icon.resize((36, 36))
                for region, minimum in (((6, 9, 18, 16), 7), ((6, 16, 18, 24), 7), ((18, 20, 29, 26), 5)):
                    if sum(display.crop(region).convert('L').histogram()[180:]) < minimum:
                        return False
            # Count colors before resampling blends the metal bezel into
            # the dark display. Normalize area to the 36px list icon.
            area = icon.width * icon.height
            colors = [(n * 36**2 / area, rgb) for n, rgb in icon.getcolors(area)]
            counts[name] = (sum(n for n, (r, g, b) in colors if b-r > 90),
                            sum(n for n, (r, g, b) in colors if r-b > 100),
                            sum(n for n, rgb in colors if max(rgb) < 80),
                            sum(n for n, (r, g, b) in colors if 90 < r < 170 and abs(b-r) < 40))
        return (counts.keys() == expected.keys()
                and counts['Files'][0] > 350 and counts['Notes'][1] > 180
                and counts['Terminal'][2] > 500 and counts['Settings'][3] > 190
                and 100 < counts['Settings'][2] < 400)

    gap = json.loads((ROOT/'ui/tokens.json').read_text())['space']['xs']
    wait(lambda: builtin_icons(grid=True), 'built-in artwork in the default launcher grid')
    send('key', 'ctrl+g')
    wait(builtin_icons, 'blue Files, gold Notes, dark Terminal and silver Settings in their Launcher rows')
    record('the four built-in Launcher icons use the Dock artwork')

    absolute = external/'应用图标 25%;.png'
    Image.new('RGB', (64, 64), ABSOLUTE_COLOR).save(absolute)
    install(absolute)
    send('type', '--clearmodifiers', '--', 'Icon Integration Probe')
    first = catalog_row(absolute)
    box = find_pixels('launcher-absolute', ABSOLUTE_COLOR, minimum=30)
    assert 34 <= box[2]-box[0] <= 38, box
    record('a Unicode absolute icon path reaches the original 36-pixel Launcher row', pixel_bounds=box)

    send('keydown', 'Return')
    try:
        wait(lambda: shell().get('launch_actions', {}).get('presses') == 1, 'real input holds the original entry')
        install('luma-proof-theme')
        themed = catalog_row('luma-proof-theme')
        find_pixels('launcher-themed', THEME_COLOR, minimum=30)
        assert themed['id'] == first['id'] and themed['entry_fingerprint'] != first['entry_fingerprint']
    finally:
        send('keyup', 'Return')
    wait(lambda: shell()['launch_actions']['presses'] == 0, 'replaced entry retires the held input')
    assert shell()['switcher_ui']['catalog_popup_native_focused']
    assert desk.window(PROBE_ID) is None
    record('a freedesktop theme icon updates the same open row and retires input tied to the replaced entry')

    # A non-regular path must never hold up the UI while fetching its icon.
    blocked = external/'not-an-image'
    os.mkfifo(blocked, 0o600)
    install(blocked)
    invalid = catalog_row(blocked)
    assert invalid['id'] == first['id']
    find_pixels('launcher-fallback', FALLBACK_COLOR, minimum=20)
    install('luma-proof-theme')
    catalog_row('luma-proof-theme')
    find_pixels('launcher-restored-theme', THEME_COLOR, minimum=30)
    record('a non-regular icon uses the bundled fallback and the live row can recover')

    send('key', 'Return')
    window = wait(lambda: desk.window(PROBE_ID), 'the original application launches')
    dock_icon('dock-theme-icon', THEME_COLOR)
    assert any(row['desktop_id'] == PROBE_ENTRY and row['pid'] == window['pid']
               for row in shell()['launches'])
    record('fresh activation opens the exact application and its Dock icon matches the Launcher')

    install(absolute)
    dock_icon('dock-updated-icon', ABSOLUTE_COLOR)
    assert desk.window(PROBE_ID)['id'] == window['id']
    record('changing the icon refreshes the same live Dock entry and keeps its window')

    desk.open_app('Files', 'org.luma.Files')
    if desk.remote:
        desk.remote.configure_output(1280, 800, 1.5)
    else:
        assert desk.control.request('set_scale', scale=1.5)['status'] == 'accepted'
    wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'real 1.5x screen')
    open_launcher('Icon Integration Probe')
    catalog_row(absolute)
    # The same live icon is also visible in the Dock. Measure only the
    # requested Launcher row on the compositor's current popup surface.
    def probe_row():
        row = shell()['switcher_ui']['catalog_actions']
        if row.get('result_desktop_id') == PROBE_ENTRY and row['result_in_view']:
            return row['result_popup_geometry']

    row = wait(probe_row, 'the icon probe row is visible')
    popup = desk.control.request('metrics')['shell_popup_geometry']
    x, y = popup['x'] + row['x'], popup['y'] + row['y']
    crop = tuple(round(value * 1.5) for value in (x, y, x+row['width'], y+row['height']))
    bounds = find_pixels('launcher-150', ABSOLUTE_COLOR, minimum=48, crop=crop)
    assert 51 <= bounds[2]-bounds[0] <= 56, bounds
    record('Launcher icon draws at the expected physical width at 1.5x', pixel_bounds=bounds)
    send('key', 'Escape')
    files = desk.window('org.luma.Files')
    state = wait(lambda: (ui := HELPERS['read'](run/'files-state.json').get('ui', {}))
                  and ui['scale'] == 1.5 and ui['listing'], 'Files at real 1.5x output')
    x, y = files['x']-files['geometry_offset']['x']+state['x'], files['y']-files['geometry_offset']['y']+state['y']
    crop = tuple(round(value * 1.5) for value in (x, y, x+52, y+state['height']))
    find_folder('files-icons-150', minimum=12, crop=crop)
    find_pixels('files-icons-150', DOCUMENT_COLOR, tolerance=2, minimum=10, crop=crop)
    record('Files draws the shared folder and document icons inside the actual scaled listing')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'application-icons-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, external = base/'home', base/'session', base/'xdg'
    home.mkdir(parents=True, mode=0o700)
    for directory in (home/'Documents', home/'Desktop/Sample Folder'):
        directory.mkdir(parents=True)
    for path in (home/'Sample.txt', home/'Desktop/Sample.txt'):
        path.write_text('Luma icon verification\n')
    theme = external/'icons/hicolor'
    (theme/'48x48/apps').mkdir(parents=True)
    (theme/'index.theme').write_text('[Icon Theme]\nName=Proof\nComment=Proof\nDirectories=48x48/apps\n\n'
                                    '[48x48/apps]\nSize=48\nType=Fixed\nContext=Applications\n')
    Image.new('RGB', (48, 48), THEME_COLOR).save(theme/'48x48/apps/luma-proof-theme.png')
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    result = dict(passed=False, remote=args.remote_input, checks=[])
    sources = [Path(__file__).resolve(), *sorted((ROOT/'ui/icons').glob('*.png'))]
    sources.extend(ROOT/name for name in ('shell/main.py', 'shell/Shell.qml', 'shell/application_icons.py',
                   'shell/DockArtwork.qml', 'ui/tokens.json',
                   'shell/DesktopItemsWindow.qml', 'files/Files.qml', 'ui/Luma/PlatformIcon.qml',
                   'scripts/run-session.py', 'scripts/desktop_catalog.py', 'scripts/application_model.py',
                   'scripts/application_service.py', 'scripts/terminal_session.py', 'tests/clients/launcher_probe.py'))
    result['source_sha256'] = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    try:
        with HELPERS['launch'](run, home, None, remote=args.remote_input, extra_env={'XDG_DATA_DIRS': str(external)}) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), external, record)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in references] == before
        record('the isolated icon session exits with the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
