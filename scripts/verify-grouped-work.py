#!/usr/bin/env python3
"""Check grouped work with actual Qt applications and native or authenticated RFB input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
overview = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))
helpers = overview['helpers']


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exercise(desk, record):
    run = desk.run
    if desk.remote:
        desk.remote.configure_output(1040, 720, 1.25)
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.25, 'fractional RFB output')
    scale = desk.state()['outputs'][0]['scale']

    def window(identity):
        return next((w for w in desk.state()['windows'] if w['id'] == identity), None)

    def mode():
        return desk.state().get('grouped_work')

    def card():
        current = mode()
        return current['cards'][0] if current and len(current['cards']) == 1 else None

    def notes_text():
        return helpers.read(run/'qt-ime.json').get('text')

    def point(box):
        return tuple(round((box[axis]+box[size]/2)*scale)
                     for axis, size in (('x', 'width'), ('y', 'height')))

    def screenshot(path):
        return capture(desk.session['display'], desk.session['xauthority'], run/path,
                       desk.session['host_window'])

    def click(box):
        desk.send('mousemove', *point(box), 'click', 1)

    def layout(row):
        return {name: row[name] for name in ('x', 'y', 'width', 'height', 'tile', 'workspace',
                                             'maximized', 'fullscreen', 'minimized')}

    def toggle():
        desk.send('key', 'Super_L+F12')

    note = wait(lambda: next((w['id'] for w in desk.state()['windows']
                             if w['title'] == 'Luma Notes' and w['visible']), None), 'Notes')
    probes = overview['launch_probe'](desk, 'wayland')
    probe_ids = {w['id'] for w in probes}
    wait(lambda: all(window(identity)['visible'] for identity in probe_ids) and window(note)['visible'],
         'all three application windows initially presented')
    assert mode() is None
    activate_window_menu(desk.control, run, note, desk.send, operation='tile_left')
    wait(lambda: (w := window(note))['tile'] == 'left' and not w['layout_pending'], 'committed tile')
    activate_window_menu(desk.control, run, note, desk.send)
    wait(lambda: window(note)['active'] and helpers.read(run/'qt-ime.json').get('focused'),
         'original Notes editor')
    desk.send('key', 'a')
    wait(lambda: notes_text() == 'a', 'baseline Notes text')
    original = {identity: layout(window(identity)) for identity in {note} | probe_ids}
    record('normal desktop shows all three windows and commits the original Notes tile')

    toggle()
    diagnostic = desk.state()
    (run/'first-toggle.json').write_text(json.dumps({
        'mode': diagnostic.get('grouped_work'),
        'keys': desk.control.request('metrics')['system_keys'],
        'windows': [{key: w[key] for key in ('id', 'title', 'application', 'active', 'visible')}
                    for w in diagnostic['windows'] if w['id'] in original],
    }, indent=2)+'\n')
    wait(lambda: mode() and window(note)['active'] and not any(window(identity)['visible'] for identity in probe_ids),
         'grouped work presents only the original Notes')
    first_card = wait(card, 'one side card represents both roots of the authenticated application')
    assert first_card['window'] in probe_ids
    index = next(i for i, probe in enumerate(probes) if probe['id'] == first_card['window'])
    x, y = point(first_card)
    step = round(24*scale)
    palettes = overview['PALETTES']

    def preview(path, palette):
        image = screenshot(path)
        return image if (image.getpixel((x-step, y)), image.getpixel((x+step, y))) == palettes[palette] else None

    image = wait(lambda: preview('01-notes-and-group.png', index), 'live Qt app pixels in the card')
    rail_left = round(first_card['x']*scale)
    normal_area = image.crop((0, 0, rail_left, image.height))
    assert not any(pixel in palettes[0]+palettes[1] for _, pixel in normal_area.getcolors(image.width*image.height))
    record('a single painted side card represents the hidden application and both roots are absent at normal size',
           representative=first_card['window'], scale=scale)

    service = run/'application-service-state.json'
    launch = wait(lambda: next((row for row in helpers.read(service).get('launches', [])
                                if row['pid'] == probes[0]['pid']), None), 'identified app process')
    commands = run/'applications'/launch['instance']
    (commands/'command.json').write_text(json.dumps(dict(operation='paint', window=index, sequence=1, palette=2)))
    wait(lambda: preview('02-live-preview.png', 2), 'hidden client repaint reaches the real card after swap')
    assert not any(window(identity)['visible'] for identity in probe_ids)
    record('a repaint from the hidden Qt application updates the real thumbnail')

    desk.send('mousemove', x, y, 'mousedown', 1, 'mousemove', 210, y, 'mouseup', 1)
    desk.send('key', 'b')
    wait(lambda: notes_text() == 'ab', 'dragged-off card leaves input with Notes')
    assert window(note)['active']
    record('releasing off a card cancels the switch and keeps typing in Notes')

    click(wait(card, 'other application card'))
    wait(lambda: all(window(identity)['visible'] for identity in probe_ids) and not window(note)['visible'],
         'both original application roots come forward together')
    back = wait(lambda: choice if (choice := card()) and choice['window'] == note else None,
                'side card for the original Notes')
    screenshot('03-application-group.png')
    click(back)
    wait(lambda: window(note)['active'] and window(note)['visible']
         and not any(window(identity)['visible'] for identity in probe_ids), 'click returns to the original Notes')
    assert all(layout(window(identity)) == previous for identity, previous in original.items())
    record('side card clicks switch groups and restore the same Notes tile, roots and workspace membership')

    desk.send('key', 'Super_L+d')
    wait(lambda: desk.state()['workspaces']['desktop_shown'] and mode() and not mode()['cards'],
         'Show Desktop removes the group and rail')
    assert all(not window(identity)['visible'] for identity in original)
    desk.send('key', 'Super_L+d')
    wait(lambda: window(note)['active'] and card(), 'Show Desktop returns to the same group')
    record('Show Desktop hides the entire grouped scene and restores it on return')

    overview['create_workspace'](desk)
    wait(lambda: mode() and not mode()['cards'], 'empty Desktop 2 does not inherit another desktop’s groups')
    desk.send('key', 'Super_L+Left')
    wait(lambda: desk.state()['workspaces']['active'] == '1' and window(note)['active'] and card(),
         'the first desktop restores its selected group')
    record('switching to an empty workspace and back restores its own group without moving windows')

    toggle()
    wait(lambda: mode() is None and all(window(identity)['visible'] for identity in original),
         'leaving grouped work restores all regular windows')
    assert all(layout(window(identity)) == previous for identity, previous in original.items())
    assert notes_text() == 'ab'
    record('leaving grouped work restores the ordinary desktop including exact original tiling and editor contents')

    files = desk.open_app('Files', 'org.luma.Files')['id']
    activate_window_menu(desk.control, run, note, desk.send)
    wait(lambda: window(note)['active'], 'Notes receives focus before manual grouping')
    original[files] = layout(window(files))
    toggle()

    def card_for(identities):
        current = mode()
        return next((entry for entry in current['cards'] if entry['window'] in identities), None) if current else None

    def shift_click(box):
        desk.send('keydown', 'Shift_L')
        try:
            click(box)
        finally:
            desk.send('keyup', 'Shift_L')

    def visible(identities):
        return all(window(identity)['visible'] for identity in identities)

    other = wait(lambda: card_for(probe_ids), 'original app group in the manual grouping scene')
    wait(lambda: card_for({files}), 'Files is a separate background group')
    desk.send('mousemove', *point(other), 'keydown', 'Shift_L', 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'card press held with Shift')
    desk.send('keyup', 'Shift_L', 'mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'discarded card press releases')
    assert window(note)['active'] and not any(window(identity)['visible'] for identity in probe_ids)
    record('changing Shift during a card click cancels the edit and preserves the focused application')

    shift_click(other)
    wait(lambda: visible(probe_ids | {note}) and window(note)['active'] and not window(files)['visible'],
         'Shift-click combines Notes and both roots of the other app')
    screenshot('04-manual-group.png')
    shift_click(wait(lambda: card_for({files}), 'third group remains reachable in the rail'))
    wait(lambda: visible(original) and mode()['cards'] == [], 'three application identities share the current group')
    record('Shift-click adds successive applications to the foreground group without moving or refocusing windows')

    desk.send('key', 'Super_L+Right')
    wait(lambda: desk.state()['workspaces']['active'] == '2' and mode()['cards'] == [],
         'a second workspace has no cards from the manually grouped desktop')
    desk.send('key', 'Super_L+Left')
    wait(lambda: desk.state()['workspaces']['active'] == '1' and visible(original) and window(note)['active'],
         'manual grouping is retained on the original workspace')
    toggle()
    wait(lambda: mode() is None and visible(original), 'exit restores the regular desktop')
    assert all(layout(window(identity)) == previous for identity, previous in original.items())
    toggle()
    wait(lambda: mode() and mode()['cards'] == [] and visible(original), 'reopening preserves the session grouping')
    record('manual membership survives switching desktops and toggling the mode with exact original geometry')

    desk.send('key', 'Super_L+F11')
    wait(lambda: window(note)['active'] and not any(window(identity)['visible'] for identity in probe_ids | {files}),
         'the focused Notes app splits from the compound group')
    remainder = wait(card, 'the other applications remain one group')
    assert remainder['window'] in probe_ids | {files}
    click(remainder)
    wait(lambda: visible(probe_ids | {files}) and not window(note)['visible'],
         'switching to the remaining compound group brings its original windows forward')
    record('splitting the focused app preserves the other applications as a single selectable group')

    activate_window_menu(desk.control, run, files, desk.send)
    wait(lambda: window(files)['active'], 'Files is focused before its workspace move')
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: (w := window(files))['workspace'] == '2' and not w['visible'],
         'move Files outside the compound group')
    assert desk.state()['workspaces']['active'] == '1'
    desk.send('key', 'Super_L+Right')
    wait(lambda: window(files)['active'] and visible({files}) and mode()['cards'] == [], 'Files is alone on Desktop 2')
    desk.send('key', 'Super_L+Shift_L+Left')
    wait(lambda: window(files)['workspace'] == '1', 'move the same Files window back')
    desk.send('key', 'Super_L+Left')
    wait(lambda: desk.state()['workspaces']['active'] == '1' and len(mode()['cards']) == 2,
         'the returned Files window has no stale manual membership')
    assert all(window(identity)['workspace'] == '1' for identity in original)
    assert notes_text() == 'ab'
    record('moving an application out and back does not revive a stale compound group')


def launch_rail_pair(desk, desktop_id):
    # All six fixtures share the same Wayland app_id. A window from an
    # earlier launch cannot establish that this confirmation succeeded.
    desk.request_app(desktop_id)

    def launched():
        state = desk.state()
        for row in state['applications']:
            if row['desktop_id'] != desktop_id or len(row['root_window_ids']) != 2:
                continue
            ready = {w['id'] for w in state['windows'] if w['application'] == row['id']
                     and w['app_id'] == overview['APP'] and w['mapped'] and w['visible'] and w['buffer']}
            pair = set(row['root_window_ids'])
            if len(pair) == 2 and pair <= ready:
                return pair

    try:
        return wait(launched, 'two mapped windows for ' + desktop_id)
    except AssertionError:
        # Teardown replaces the live Launcher confirmation state.
        desk.record_launch_state('mapping_timeout', helpers.read(desk.run/'shell-state.json'))
        raise


def exercise_overflow(desk, record):
    def configure(width, height, scale):
        if desk.remote:
            desk.remote.configure_output(width, height, scale)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        wait(lambda: (output := desk.state()['outputs'][0])['width'] == width
             and output['height'] == height and output['scale'] == scale, 'actual rail output size')

    def scene():
        return desk.state().get('grouped_work') or {}

    def cards():
        return scene().get('cards', [])

    def offset():
        return (scene().get('scroll') or {}).get('offset')

    def card_ids():
        return [row['window'] for row in cards()]

    def active():
        return next((w['id'] for w in desk.state()['windows'] if w['active']), None)

    def point(card):
        return tuple(round((card[key]+card[size]/2)*scale)
                     for key,size in (('x','width'),('y','height')))

    def screenshot(name):
        return capture(desk.session['display'], desk.session['xauthority'], desk.run/name,
                       desk.session['host_window'])

    scale = 1.25 if desk.remote else 1.0
    configure(960, 560, scale)
    note = wait(lambda: next((w['id'] for w in desk.state()['windows']
                             if w['title'] == 'Luma Notes' and w['visible']), None), 'real Notes')
    fixtures = []
    app_id = overview['APP']
    for index in range(6):
        desktop_id = f'org.luma.RailProbe{index}.desktop'
        name = f'Rail probe {index}'
        install_fixture_entry(desk.run.parent/'profile/data', desktop_id, name,
                              [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/dock_thumbnail_probe.py'],
                              visible=True, app_ids=[app_id])
        fixtures.append(launch_rail_pair(desk, desktop_id))
        # Each unpinned application grows the Dock and moves Launcher.
        wait(lambda: any(button.get('desktop_id') == desktop_id for button in
                         helpers.read(desk.run/'shell-state.json').get('switcher_ui', {}).get('dock_buttons', [])),
             'Dock includes the new application before the next launch')

    activate_window_menu(desk.control, desk.run, note, desk.send)
    wait(lambda: active() == note, 'Notes focus before opening the full rail')
    desk.send('key', 'Super_L+F12')
    initial = wait(card_ids, 'the first rail viewport has visible cards')
    assert len(initial) < len(fixtures)
    first = cards()[0]
    sample = (round((first['x']-7)*scale), round((first['y']+6)*scale))
    def top_thumb():
        pixel = screenshot('01-rail-top.png').getpixel(sample)
        return pixel if sum(pixel) > 440 else None

    before = wait(top_thumb, 'actual scrollbar at the top') if offset() is not None else None
    desk.send('mousemove', *point(first), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'physical rail card press')
    desk.send('click', 5)
    def changed():
        current = scene()
        ids = [row['window'] for row in current.get('cards', [])]
        return current if ids and ids != initial else None

    moved = wait(changed, 'a real downward wheel shows another group')
    assert moved['scroll']['offset'] == 1, (initial, moved)
    desk.send('click', 4)
    wait(lambda: card_ids() == initial and offset() == 0, 'upward wheel returns to the first page')
    desk.send('mouseup', 1, 'key', 'r')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'r', 'released old card leaves typing in Notes')
    assert active() == note
    record('wheel scroll cancels a held card even when the original card returns before release')

    limit = len(fixtures) - len(initial)
    for position in range(1, limit+1):
        desk.send('click', 5)
        wait(lambda: offset() == position, 'one row per wheel step')
    desk.send('click', 5, 'key', 's')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'rs', 'Notes receives input after the last scroll')
    assert offset() == limit and scene()['scroll']['total'] == len(fixtures)
    bottom = wait(lambda: pixel if sum(pixel := screenshot('02-rail-bottom.png').getpixel(sample)) < sum(before)
                  else None, 'the composited scroll thumb moves down the track')
    record('all rows can be reached without wrapping and the real scrollbar tracks the position',
           top_pixel=before, tail_pixel=bottom, total=len(fixtures), at_once=len(initial))

    target = cards()[-1]
    assert target['window'] not in initial
    original = next(group for group in fixtures if target['window'] in group)
    desk.send('mousemove', *point(target), 'click', 1)
    wait(lambda: active() in original and original <= {
        w['id'] for w in desk.state()['windows'] if w['visible']
    }, 'clicking the last hidden group shows both of its original windows')
    record('clicking a scrolled-in card activates the exact formerly unreachable group',
           representative=target['window'])

    index = fixtures.index(original)
    launch = wait(lambda: next((entry for entry in helpers.read(desk.run/'application-service-state.json').get('launches', [])
                                if entry['desktop_id'] == f'org.luma.RailProbe{index}.desktop'), None),
                  'the selected group has its own actual Qt process')
    wheel_log = desk.run/'applications'/launch['instance']/'wheel.jsonl'
    center = next(w for w in desk.state()['windows'] if w['id'] == active())
    desk.send('mousemove', *point(center))
    wait(lambda: desk.control.request('metrics')['pointer_window'] in original,
         'the pointer is over an actual application window outside the rail')

    def app_wheel_deltas(count):
        rows = wheel_log.read_text().splitlines() if wheel_log.exists() else []
        return [json.loads(row)['vertical'] for row in rows] if len(rows) >= count else None

    desk.send('click', 5)
    assert wait(lambda: app_wheel_deltas(1), 'ordinary Qt window receives the downward pulse') == [-120]
    desk.send('click', 4)
    assert wait(lambda: app_wheel_deltas(2), 'ordinary Qt window receives the upward pulse') == [-120, 120]
    assert offset() == limit
    record('wheel input outside the rail reaches the application once per tick in both directions')

    configure(1152, 780, 1.0)
    wait(lambda: offset() == 0 and len(cards()) == len(fixtures), 'larger output clamps the rail to a single viewport')
    screenshot('03-rail-expanded.png')
    assert active() in original
    record('enlarging the output exposes every group and clears the scroll offset without changing focus')

    activate_window_menu(desk.control, desk.run, note, desk.send)
    scale = 1.25 if desk.remote else 1.0
    configure(960, 560, scale)
    wait(lambda: active() == note and offset() == 0, 'Notes and the compact rail are ready for keyboard input')
    initial = card_ids()

    def open_keyboard():
        desk.send('key', 'Super_L+F8')
        return wait(lambda: scene().get('keyboard_selected'), 'keyboard selects an actual work group')

    assert open_keyboard() == initial[0]
    first = cards()[0]
    ring_point = (round((first['x']+1)*scale), round((first['y']+12)*scale))

    def focus_ring():
        pixel = screenshot('04-rail-keyboard.png').getpixel(ring_point)
        return pixel if pixel[2] >= 230 and 110 <= pixel[1] <= 170 else None

    ring = wait(focus_ring, 'the keyboard selection has a rendered focus ring')
    desk.send('key', 'Down')
    wait(lambda: scene().get('keyboard_selected') == initial[1], 'Down selects the next group without activating')
    desk.send('key', 'End')
    last = wait(lambda: selected if (selected := scene().get('keyboard_selected')) not in [None, *initial] else None,
                'End reveals a group beyond the first viewport')
    group = next(identities for identities in fixtures if last in identities)
    assert offset() == limit and active() == note
    desk.send('key', 'z', 'Escape', 't')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'rst', 'only the key after Escape reaches Notes')
    assert not scene()['keyboard_active'] and active() == note
    record('keyboard shows a focus ring, reveals groups beyond the viewport and returns typing to Notes on Escape',
           highlighted_pixel=ring)

    open_keyboard()
    desk.send('key', 'Home')
    wait(lambda: offset() == 0 and scene().get('keyboard_selected') == initial[0], 'Home returns to the first group')
    desk.send('key', 'End', 'space')
    wait(lambda: group <= {w['id'] for w in desk.state()['windows'] if w['visible']} and active() == note
         and not scene()['keyboard_active'], 'Space joins the selected group without transferring focus')
    desk.send('key', 'Super_L+F11')
    wait(lambda: not any(w['id'] in group and w['visible'] for w in desk.state()['windows']),
         'keyboard split hides the original group again')
    open_keyboard()
    desk.send('key', 'End', 'Return')
    wait(lambda: active() in group and not scene()['keyboard_active'], 'Enter activates the exact selected group')
    record('keyboard Space merges the selected group and Enter activates it after splitting')

    activate_window_menu(desk.control, desk.run, note, desk.send)
    wait(lambda: active() == note, 'Notes focus before original group exits')
    open_keyboard()
    desk.send('key', 'End')
    wait(lambda: scene().get('keyboard_selected') in group, 'the original group is selected before it exits')
    commands = desk.run/'applications'/launch['instance']
    (commands/'command.json').write_text(json.dumps(dict(operation='quit', window=0, sequence=1)))
    wait(lambda: scene()['keyboard_active'] and scene()['keyboard_selected'] is None
         and not any(w['id'] in group for w in desk.state()['windows']),
         'a closed group leaves the old selection invalid')
    desk.send('key', 'Return', 'u')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'rstu',
         'the stale Enter neither activates the neighboring group nor reaches Notes')
    assert active() == note and not scene()['keyboard_active']
    record('closing the keyboard-selected group retires its exact selection and preserves the original app')

    if desk.remote:
        open_keyboard()
        desk.remote.close(desk.control)
        assert not scene()['keyboard_active']
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        desk.send('key', 'v')
        wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'rstuv',
             'the next lease types in the original Notes window')
        record('retiring the authenticated RFB lease cancels navigation and the next lease restores Notes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--overflow', action='store_true', help='exercise a rail with more groups than fit on screen')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='grouped-work-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run = base/'session'
    home = base/'home'
    home.mkdir(mode=0o700)
    sources = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'dependencies/winit/source.json',
               *sorted((ROOT/'dependencies/winit').glob('*.patch')),
               *[ROOT/'scripts'/name for name in ('verify-window-overview.py', 'verify-session-profile.py',
                                                 'validation_remote.py', 'validation_dock.py', 'run-session.py',
                                                 'application_model.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], overflow=args.overflow,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  gpu_validation=False, source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})

    def record(name, **details):
        print(name, flush=True)
        result['checks'].append(dict(name=name, passed=True, **details))

    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    result['reference_before'] = [path_identity(path) for path in reference]
    try:
        product, bundle, launch = ROOT, None, helpers.launch
        flags = []
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            flags += ['--profile', bundle['profile']]
        with launch(run, home, base/'profile', remote=args.remote_input, extra_args=flags) as (process, session):
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            result['running_core_sha256'] = digest(Path(f"/proc/{session['compositor_pid']}/exe"))
            assert result['running_core_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    validate = exercise_overflow if args.overflow else exercise
                    validate(desk, record)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        result['reference_after'] = [path_identity(path) for path in reference]
        assert process.returncode == 0 and result['reference_after'] == result['reference_before']
        assert all(digest(ROOT/name) == expected for name, expected in result['source_sha256'].items())
        record('clean shutdown leaves the reference display and lock untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
