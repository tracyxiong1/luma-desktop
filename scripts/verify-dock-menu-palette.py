#!/usr/bin/env python3
"""Measure the live native Dock window menu against the current appearance palette."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import runpy
from struct import iter_unpack
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import open_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
HELPERS, NOTES = RECOVERY['helpers'], RECOVERY['notes']
ROOTS, FOCUS_NOTES = RECOVERY['roots'], RECOVERY['focused']
luminance = runpy.run_path(str(ROOT/'scripts/verify-control-palette.py'))['luminance']


def rgb(value):
    return tuple(bytes.fromhex(value.removeprefix('#')))


def ratio(foreground, background):
    dark, light = sorted((luminance(foreground) + .05, luminance(background) + .05))
    return round(light / dark, 3)


def sample(image, box, dock, inks, *, border=None):
    offset = dock['geometry_offset']
    left, top = dock['x']-offset['x']+box['x'], dock['y']-offset['y']+box['y']
    x, y, right, bottom = map(round, (left, top, left+box['width'], top+box['height']))
    assert 0 <= x < right <= image.width and 0 <= y < bottom <= image.height, (x, y, right, bottom)
    interior = Counter(iter_unpack('BBB', image.crop((x+3, y+2, right-3, bottom-2)).tobytes()))
    background = interior.most_common(1)[0][0]
    ink = rgb(inks)
    candidates = (color for color,count in interior.items() if count >= 3)
    foreground = ink if interior[ink] >= 3 else max(candidates, key=lambda color: ratio(color, background))
    return dict(background=background, text=foreground, contrast=ratio(foreground, background),
                intended_ink_pixels=interior[ink],
                focus_edge_pixels=(Counter(iter_unpack('BBB', image.crop((x+8, y, right-8, y+2)).tobytes()))[rgb(border)]
                                   if border else None))


def exercise(desk, preference, source, base, result):
    if desk.remote:
        desk.remote.configure_output(1120, 760, 1)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 1120
             and out['height'] == 760 and out['scale'] == 1, 'RFB presents the requested viewport')
    first = desk.open_app('Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
    FOCUS_NOTES(desk, first, 1)
    NOTES.click_button(desk, first, 'newNoteWindow')
    second = wait(lambda: next((w for w in ROOTS(desk.control) if w['id'] != first['id']), None),
                  'the same Notes process opens a second window')
    assert first['pid'] == second['pid']
    menu, opened, _ = open_window_menu(desk.control, desk.run, first['id'], desk.send)
    selected = wait(lambda: next((row['window'] for row in (menu() or {}).get('items', []) if row['focused']), None),
                    'the opened Dock menu focuses its original window row')
    desk.send('key', 'Right')

    def focused_menu():
        current = menu()
        if current and current['native_focused'] and current['opening'] == opened['opening'] and any(
                control['operation'] == 'minimize' and control['focused'] and control['in_view']
                for control in current['state_controls']):
            return current
    wait(focused_menu, 'the original Minimize button has keyboard focus')
    appearance = desk.run/'appearance'/f"{desk.session['shell_pid']}.json"
    scenarios = (
        ('cold-dark', 'dark', False),
        ('live-light', 'light', False),
        ('live-dark', 'dark', False),
        ('dark-high-contrast', 'dark', True),
    )
    for name, mode, high in scenarios:
        if name != 'cold-dark':
            write_private_json(preference, dict(version=1, scheme=mode, high_contrast=high, dock_position='right'))
        wait(lambda: (state := HELPERS.read(appearance)).get('scheme') == mode
             and state.get('high_contrast') == high, 'the original Shell adopts '+name)
        colors = source['highContrastColors' if high else 'colors'][mode]

        def frame():
            current = focused_menu()
            if not current:
                return None
            controls = {c['operation']: c for c in current['state_controls']}
            minimize, close, restore = (controls[op] for op in ('minimize', 'close', 'unmaximize'))
            legacy = 'bundle' in result and restore['visible']
            fill = controls['maximize']
            assert all(c['visible'] and c['in_view'] and c['window'] == selected and c['geometry']['enabled']
                       for c in (minimize, close, fill, controls['fullscreen']))
            if legacy:
                assert restore['in_view'] and restore['window'] == selected and not restore['geometry']['enabled']
            else:
                assert not any(controls[op]['visible'] for op in ('unmaximize', 'unfullscreen', 'untile'))
                assert minimize['geometry']['y'] == fill['geometry']['y']
                assert controls['fullscreen']['geometry']['y'] == controls['center']['geometry']['y']
            if 'bundle' not in result:
                tiles = [c for c in current['state_controls'] if c['operation'].startswith('tile_')]
                pairs = [c for c in current['state_controls'] if c['operation'].startswith('arrange_')]
                assert len(tiles) == 8 and len(pairs) == 4
                for group in (tiles[:4], tiles[4:], pairs):
                    assert all(c['visible'] and c['in_view'] for c in group)
                    boxes = [c['geometry'] for c in group]
                    assert len({box['y'] for box in boxes}) == 1
                    assert all(a['x'] + a['width'] < b['x'] for a, b in zip(boxes, boxes[1:]))
                assert current.get('options_action', current['pin_action'])['in_view']
            rows = {row['window']: row['geometry'] for row in current['items']}
            snapshot = desk.state()
            dock = next(w for w in snapshot['windows'] if w.get('shell_panel') == 'dock' and w['visible'])
            heading = current.get('action_heading') or dict(minimize['geometry'], y=minimize['geometry']['y']-17, height=13)
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            if 'bundle' not in result:
                # Notes leaves a gutter on either side of the fitted live window.
                preview = snapshot.get('dock_thumbnail')
                if not preview or str(preview['window']) != selected:
                    return None
                source_window = next(w for w in snapshot['windows'] if str(w['id']) == selected)
                mid = preview['y'] + preview['height']//2
                fitted = round(source_window['width'] * preview['height'] / source_window['height'])
                left = preview['x'] + (preview['width'] - fitted)//2
                for x, edge in ((preview['x']+6, left), (preview['x']+preview['width']-6, left+fitted)):
                    background = image.getpixel((x, mid))[:3]
                    if background != rgb(colors['sidebar']):
                        return None
                    if all(image.getpixel((edge+dx, mid))[:3] == background for dx in range(-1, 2)):
                        return None
                # Selection remains identifiable without hue after focus enters the action grid.
                for window, row in rows.items():
                    x, y = (round(dock[k]-dock['geometry_offset'][k]+row[k]) for k in ('x', 'y'))
                    center = y + round(row['height']/2)
                    gutter = image.crop((x+4, center-7, x+22, center+7)).convert('RGB')
                    ink = rgb(colors['onAccent' if window == selected else 'text'])
                    # Include antialiased edges of the two diagonal strokes.
                    pixels = sum(max(abs(a-b) for a,b in zip(pixel, ink)) <= 32
                                 for pixel in iter_unpack('BBB', gutter.tobytes()))
                    if (window == selected and pixels < 8) or (window != selected and pixels):
                        return None
                # Sample symbol and text independently so a missing label cannot
                # pass on the strength of the icon, or vice versa.
                for action in (minimize, fill, controls['fullscreen'], close, controls['application_overview']):
                    box = action['geometry']
                    x, y = (round(dock[k]-dock['geometry_offset'][k]+box[k]) for k in ('x', 'y'))
                    target = rgb(colors['text' if box['enabled'] else 'disabled'])
                    # Thin strokes on the 2x canvas blend with the panel when downsampled.
                    for start, end, tolerance in ((5, 23, 52), (27, round(box['width'])-3, 34)):
                        patch = image.crop((x+start, y+5, x+end, y+21)).convert('RGB')
                        count = sum(max(abs(a-b) for a,b in zip(pixel, target)) < tolerance
                                    for pixel in iter_unpack('BBB', patch.tobytes()))
                        if count < 12:
                            result['missing_ink'] = [name, action['operation'], start, count]
                            return None
                result.pop('missing_ink', None)
                # The selected pane must carry the accent in each enabled diagram.
                for control in tiles + pairs:
                    box = control['geometry']
                    if not box['enabled']:
                        continue
                    x, y = (round(dock[k]-dock['geometry_offset'][k]+box[k]) for k in ('x', 'y'))
                    icon = image.crop((x, y, x+round(box['width']), y+round(box['height'])))
                    if sum(n for n, color in icon.convert('RGB').getcolors(icon.width*icon.height)
                           if color == rgb(colors['accent'])) < 50:
                        return None
            measurements = dict(
                heading=sample(image, heading, dock, colors['text']),
                selected=sample(image, rows[selected], dock, colors['onAccent']),
                unselected=sample(image, next(row for key,row in rows.items() if key != selected), dock, colors['text']),
                minimize=sample(image, minimize['geometry'], dock, colors['text'], border=colors['focus']),
                close=sample(image, close['geometry'], dock, colors['text']),
                fill=sample(image, fill['geometry'], dock, colors['text']),
            )
            if legacy:
                measurements['disabled'] = sample(image, restore['geometry'], dock, colors['disabled'])
            measured = dict(opening=current['opening'], threshold=4.5, measurements=measurements)
            result['samples'][name] = measured
            in_palette = all(value['intended_ink_pixels'] >= 3 for value in measurements.values())
            readable = all(value['contrast'] >= 4.5 for key,value in measurements.items() if key != 'disabled')
            if (in_palette and readable and measurements['minimize']['focus_edge_pixels'] >= 12
                    and measurements['selected']['background'] == rgb(colors['accent'])
                    and (not legacy or measurements['disabled']['background'] == rgb(colors['panel']))):
                path = base/(name+'.png')
                image.save(path)
                measured['screenshot_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
                return measured
        outcome = wait(frame, f'{name} paints menu labels, window commands and focus in the expected colors')
        result['checks'].append(name)
        print(name, min(row['contrast'] for key,row in outcome['measurements'].items() if key != 'disabled'), flush=True)

    desk.send('key', 'Escape')
    wait(lambda: menu() is None, 'Escape dismisses the original popup after recoloring')
    desk.send('key', 'Escape')
    wait(lambda: not desk.state()['dock_keyboard']['active'], 'Escape restores the original editor')
    desk.send('type', '--clearmodifiers', '--', 'palette verified')
    NOTES.note_state(desk.run, second, 'palette verified', dirty=True, slot=2)
    result['checks'].append('original Notes editor remains editable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='dock-menu-palette-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, remote=args.remote_input, checks=[], samples={})
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    source = json.loads((product/'ui/tokens.json').read_text())
    result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()
    if not bundle:
        result['symbol_sha256'] = hashlib.sha256((product/'shell/PanelSymbol.qml').read_bytes()).hexdigest()
        result['symbol_shape_sha256'] = hashlib.sha256((product/'shell/SymbolShape.qml').read_bytes()).hexdigest()
    try:
        with tempfile.TemporaryDirectory(prefix='luma-dock-menu-palette-') as directory:
            home, profile = (Path(directory)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            preference = profile/'config/luma/appearance.json'
            preference.parent.mkdir(mode=0o700)
            write_private_json(preference, dict(version=1, scheme='dark', dock_position='right'))
            run = base/'session'
            with launch(run, home, profile, remote=args.remote_input, demo=False,
                        extra_args=('--profile', bundle['profile'] if bundle else 'release'),
                        extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['core'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), preference, source, base, result)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
