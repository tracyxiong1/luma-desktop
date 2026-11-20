#!/usr/bin/env python3
"""Check grouped work with actual Qt applications and native or authenticated RFB input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='grouped-work-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run = base/'session'
    home = base/'home'
    home.mkdir(mode=0o700)
    sources = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py',
               *[ROOT/'scripts'/name for name in ('verify-window-overview.py', 'verify-session-profile.py',
                                                 'validation_remote.py', 'validation_dock.py', 'run-session.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  gpu_validation=False, source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})

    def record(name, **details):
        print(name, flush=True)
        result['checks'].append(dict(name=name, passed=True, **details))

    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    result['reference_before'] = [path_identity(path) for path in reference]
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input) as (process, session):
            result['running_core_sha256'] = digest(Path(f"/proc/{session['compositor_pid']}/exe"))
            assert result['running_core_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), record)
                finally:
                    if remote:
                        remote.close(control)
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
