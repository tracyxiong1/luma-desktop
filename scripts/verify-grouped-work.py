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
