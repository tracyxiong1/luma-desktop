#!/usr/bin/env python3
"""Exercise real window overview frames and input in an isolated session."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('session_helpers', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
APP = 'org.luma.DockThumbnailProbe'
PALETTES = (((213, 44, 74), (232, 125, 56)),
            ((46, 115, 197), (32, 159, 127)),
            ((127, 58, 194), (214, 180, 62)))


def exercise(desk, backend, record):
    run = desk.run
    profile = run.parent/'profile'
    fixture = ROOT/'tests/clients/dock_thumbnail_probe.py'
    argv = [ROOT/'.local/venv/bin/python', fixture]
    app_id = APP
    if backend == 'x11':
        argv += ['-platform', 'xcb']
        app_id = fixture.name
    install_fixture_entry(profile/'data', APP+'.desktop', 'Thumbnail Probe',
                          argv, visible=True, app_ids=[app_id])
    if desk.remote:
        desk.remote.configure_output(960, 600, 1.25)
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.25, 'fractional output applied')
    scale = desk.state()['outputs'][0]['scale']

    def overview():
        return desk.control.request('metrics')['overview']

    def window(identity):
        return next((w for w in desk.state()['windows'] if w['id'] == identity), None)

    def active():
        return next((w['id'] for w in desk.state()['windows'] if w['active']), None)

    def notes_text():
        return helpers.read(run/'qt-ime.json').get('text')

    def slot(model, identity):
        return next(row for row in model['slots'] if row['window'] == identity)

    def open_overview(scope):
        assert overview() is None
        desk.send('key', 'Super_L+F9' if scope == 'workspace' else 'Super_L+F10')
        model = wait(overview, 'the compositor presents the overview')
        assert model['scope'] == scope, model
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'the opening chord has released')
        return model

    def point(row):
        return tuple(round((row[axis]+row[size]/2)*scale)
                     for axis, size in (('x', 'width'), ('y', 'height')))

    def pixel_check(name, samples, *, expect_empty=None):
        destination = run/f'{name}.png'
        def expected_frame():
            image = capture(desk.session['display'], desk.session['xauthority'], destination,
                            desk.session['host_window'])
            actual = {}
            for label, row, palette in samples:
                x, y = point(row)
                step = round(min(row['width'], row['height'])*scale/6)
                colors = (image.getpixel((x-step, y)), image.getpixel((x+step, y)))
                if colors != PALETTES[palette]:
                    return None
                actual[label] = colors
            if expect_empty:
                x, y = point(expect_empty)
                if image.getpixel((x, y)) != image.getpixel((10, 10)):
                    return None
            return actual
        return wait(expected_frame, 'actual composited pixels for '+name)

    note = wait(lambda: next((w['id'] for w in desk.state()['windows']
                             if w['title'] == 'Luma Notes' and w['visible']), None), 'Notes is visible')
    desktop_windows = {note}
    if backend == 'x11':
        desktop_windows.add(wait(lambda: next((w['id'] for w in desk.state()['windows']
                            if w['title'] == 'Luma X11 Probe' and w['visible']), None), 'GTK X11 probe is visible'))
    desk.open_app('Thumbnail Probe', app_id, desktop_id=APP+'.desktop')
    def grouped_windows():
        rows = [w for w in desk.state()['windows']
                if w['app_id'] == app_id and w['mapped'] and w['backend'] == backend
                and (w.get('buffer') or {}).get('width') and w['application']]
        return rows if len(rows) == 2 and rows[0]['application'] == rows[1]['application'] else None

    probes = wait(grouped_windows, 'both painted windows belong to the same identified application')
    first, second = (w['id'] for w in sorted(probes, key=lambda w: w['title']))
    launch = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                              if row['desktop_id'] == APP+'.desktop' and row['pid'] == probes[0]['pid']), None),
                  'the real application process has a state directory')
    commands = run/'applications'/launch['instance']
    sequence = 0

    def command(operation, index, **data):
        nonlocal sequence
        sequence += 1
        (commands/'command.json').write_text(json.dumps(dict(operation=operation, window=index,
                                                             sequence=sequence, **data)))
        wait(lambda: (commands/'processed').is_file() and (commands/'processed').read_text() == str(sequence),
             'the fixture processes '+operation)

    activate_window_menu(desk.control, run, note, desk.send)
    wait(lambda: active() == note and helpers.read(run/'qt-ime.json').get('focused'),
         'real Dock focuses the Notes editor')
    desk.send('key', 'q')
    wait(lambda: notes_text() == 'q', 'Notes receives baseline input')
    model = open_overview('workspace')
    assert {row['window'] for row in model['slots']} == desktop_windows | {first, second}, model
    one, two = slot(model, first), slot(model, second)
    samples = [('first', one, 0), ('second', two, 1)]
    record('workspace overview shows two distinct live app surfaces in the same frame',
           pixels=pixel_check('workspace', samples))

    command('paint', 0, palette=2)
    record('a real repaint updates one card while the other remains unchanged',
           pixels=pixel_check('workspace-repainted', [('first', one, 2), samples[1]]))

    desk.send('key', 'z', 'Tab')
    changed = wait(lambda: value if (value := overview())['selected_slot'] != model['selected_slot'] else None,
                   'Tab selects another window')
    def highlight_moves():
        image = capture(desk.session['display'], desk.session['xauthority'], run/'workspace-selection.png',
                        desk.session['host_window'])
        def border(index):
            row = changed['slots'][index]
            return image.getpixel((round((row['x']+1)*scale), point(row)[1]))
        old, new = border(model['selected_slot']), border(changed['selected_slot'])
        return (old, new) if old[2] < 130 and new[2] > 230 else None
    borders = wait(highlight_moves, 'the visible selection border follows keyboard navigation')
    desk.send('key', 'Escape')
    wait(lambda: overview() is None and active() == note and helpers.read(run/'qt-ime.json').get('focused'),
         'Escape preserves the original editor focus')
    desk.send('key', 'm')
    wait(lambda: notes_text() == 'qm', 'overview typing stays out of Notes')
    record('keyboard navigation redraws the selection, and cancellation isolates application input', borders=borders)

    model = open_overview('workspace')
    desk.send('mousemove', *point(slot(model, first)), 'click', 1)
    wait(lambda: overview() is None and active() == first, 'the clicked card activates its exact root')
    record('a pointer click focuses the exact first window')

    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'second window is minimized through the Dock')
    activate_window_menu(desk.control, run, first, desk.send)
    wait(lambda: active() == first, 'first window remains the front application')
    model = open_overview('application')
    assert {row['window'] for row in model['slots']} == {first, second}, model
    pixels = pixel_check('application-minimized', [('second', slot(model, second), 1)])
    assert window(second)['minimized']
    desk.send('key', 'Tab', 'Return')
    wait(lambda: overview() is None and active() == second and not window(second)['minimized'],
         'the original minimized card restores and gains focus')
    record('application overview limits scope and restores the original minimized window by keyboard', pixels=pixels)

    model = open_overview('application')
    one, two = slot(model, first), slot(model, second)
    desk.send('mousemove', *point(one), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'original press reaches the compositor')
    command('close', 0)
    after = wait(lambda: value if (value := overview()) and
                 any(row['window'] is None for row in value['slots']) else None, 'the original card is withdrawn')
    assert slot(after, second) == two
    pixels = pixel_check('closed-during-pointer-hold', [('second', two, 1)], expect_empty=one)
    desk.send('mousemove', *point(two), 'mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'paired release is consumed')
    assert overview() == after and active() == second
    desk.send('mousemove', *point(two), 'click', 1)
    wait(lambda: overview() is None and active() == second, 'a fresh click can choose the remaining window')
    record('closing one card leaves the remaining card fixed and invalidates the in-flight selection',
           pixels=pixels, before=model['slots'], after=after['slots'])

    if desk.remote:
        model = open_overview('application')
        desk.send('mousemove', *point(slot(model, second)), 'mousedown', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'button is held by the original lease')
        retired = desk.remote.close(desk.control)
        assert overview() is None and desk.control.request('metrics')['pointer_buttons_pressed'] == 0
        desk.remote = RemoteInput(desk.session, run, desk.control)
        open_overview('application')
        desk.send('key', 'Escape')
        wait(lambda: overview() is None and active() == second, 'fresh lease opens and closes its own scene')
        record('an authenticated RFB disconnect dismisses overview and clears a held card gesture',
               terminal_count=retired['terminal_count'])

    def workspace_action(label, destination):
        def panel():
            return helpers.read(run/'shell-state.json').get('top_panel', {})
        bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        desk.click(bar, wait(lambda: panel().get('desktop_button'), 'native Desktops button'))
        wait(lambda: panel().get('menu', {}).get('native_focused'), 'actual workspace menu focus')
        action = wait(lambda: next((row['geometry'] for row in panel()['menu']['actions']
                                   if row['name'] == label and row['visible'] and row['enabled']), None), label)
        desk.click(bar, action)
        wait(lambda: not panel()['menu']['visible'] and desk.state()['workspaces']['active'] == destination,
             label+' takes effect')

    workspace_action('New Desktop', '2')
    empty = open_overview('workspace')
    assert not empty['slots'] and empty['selected_slot'] is None
    assert [row['workspace'] for row in empty['workspace_targets']] == [1, 2]
    desk.send('key', 'Escape')
    wait(lambda: overview() is None, 'empty workspace overview can be dismissed')
    desk.send('key', 'Super_L+Left')
    wait(lambda: desk.state()['workspaces']['active'] == '1', 'real shortcut returns to Desktop 1')
    wait(lambda: active() == second, 'returning to Desktop 1 restores the surviving window')

    def workspace():
        return desk.state()['workspaces']['active']

    def target(model, destination):
        return next(row for row in model['workspace_targets'] if row['workspace'] == destination)

    def start_drag(model, source, destination):
        desk.send('mousemove', *point(slot(model, source)), 'mousedown', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'physical drag press')
        desk.send('mousemove', *point(target(model, destination)))
        return wait(lambda: preview if (view := overview()) and (preview := view['drag'])
                    and preview['window'] == source and preview['target'] == destination else None,
                    'the exact dragged window reaches its workspace target')

    def release():
        desk.send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'physical drag release')

    def click_workspace(model, destination):
        desk.send('mousemove', *point(target(model, destination)), 'click', 1)
        wait(lambda: overview() is None and workspace() == str(destination),
             'the actual workspace tile selects its desktop')

    assert window(second)['workspace'] == '1'
    model = open_overview('workspace')
    preview = start_drag(model, second, 2)
    assert workspace() == '1' and window(second)['workspace'] == '1'
    paint = pixel_check('dragged-window', [('ghost', preview, 1)])
    box = target(model, 2)
    tx, ty = point(box)
    def highlighted():
        image = capture(desk.session['display'], desk.session['xauthority'], run/'workspace-drop-target.png',
                        desk.session['host_window'])
        edge = image.getpixel((round((box['x']+1)*scale), ty))
        label = image.getpixel((tx, ty-round(6*scale)))
        return (edge, label) if edge[0] < 130 and edge[1] > 220 and label[0] > 205 else None
    indicator = wait(highlighted, 'the numbered workspace tile is visibly highlighted')
    desk.send('key', 'Escape')
    wait(lambda: overview() is None, 'Escape cancels the lifted card')
    release()
    assert workspace() == '1' and window(second)['workspace'] == '1'
    record('the lifted card and labeled drop target render while held, and Escape cancels the move',
           pixels=paint, indicator=indicator)

    model = open_overview('workspace')
    start_drag(model, second, 2)
    desk.send('mousemove', *point(slot(model, second)))
    release()
    assert overview() is not None and window(second)['workspace'] == '1'
    record('a drag that returns to its source card does not activate or relocate it')

    desk.send('key', 'Escape')
    wait(lambda: overview() is None, 'scene closed before reopening the first test window')
    command('show', 0)
    replacement = wait(lambda: next((w['id'] for w in desk.state()['windows']
                                    if w['title'] == 'Thumbnail probe 0' and w['visible']), None),
                       'the test application shows a first window again')
    model = open_overview('workspace')
    original = slot(model, second)
    start_drag(model, replacement, 2)
    command('close', 0)
    wait(lambda: (view := overview()) and view['drag'] is None
         and any(row['window'] is None for row in view['slots']), 'closing the lifted window retires its gesture')
    release()
    assert workspace() == '1' and window(second)['workspace'] == '1' and slot(overview(), second) == original
    desk.send('key', 'Escape')
    wait(lambda: overview() is None, 'scene closed before opening the modal')
    record('closing a lifted window over another desktop leaves adjacent cards and both desktops intact')

    if desk.remote:
        model = open_overview('workspace')
        start_drag(model, second, 2)
        desk.remote.configure_output(880, 560, scale)
        wait(lambda: desk.state()['outputs'][0]['width'] == 880 and overview().get('drag') is None,
             'a changed viewport retires the old coordinate frame')
        desk.send('mousemove', *point(target(overview(), 2)))
        release()
        assert workspace() == '1' and window(second)['workspace'] == '1'
        desk.send('key', 'Escape')
        wait(lambda: overview() is None, 'resized scene closes')

        model = open_overview('workspace')
        start_drag(model, second, 2)
        terminal = desk.remote.close(desk.control)
        assert overview() is None and window(second)['workspace'] == '1'
        desk.remote = RemoteInput(desk.session, run, desk.control)
        record('resize and remote lease retirement each cancel a hovered drop before it can move a window',
               terminal_count=terminal['terminal_count'])
    else:
        peer = X11Windows(desk.session['display'], desk.session['xauthority'])
        other = peer.create('Luma isolated overview focus target')
        peer.map(other)
        try:
            model = open_overview('workspace')
            start_drag(model, second, 2)
            desk.send('windowfocus', '--sync', other)
            wait(lambda: overview() is None and desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
                 'native host focus change dismisses the held drag')
            desk.send('windowfocus', '--sync', desk.session['host_window'])
            release()
            assert workspace() == '1' and window(second)['workspace'] == '1'
        finally:
            peer.destroy(other)
            peer.close()
        record('native host focus loss retires the hovered drop and permits a fresh input sequence')

    command('open-child', 1)
    def modal_pair():
        windows = desk.state()['windows']
        parent = next(w for w in windows if w['id'] == second)
        child = next((w for w in windows if w['title'] == 'Overview modal child' and w['visible']), None)
        return child if child and child['parent'] == second and child['application'] == parent['application'] else None

    try:
        modal = wait(modal_pair, 'the real dialog is linked to its mapped parent')['id']
    except AssertionError:
        for row in desk.state()['windows']:
            if row['title'] in ('Overview modal child', 'Thumbnail probe 1'):
                print({key: row[key] for key in ('id', 'title', 'backend', 'application', 'parent',
                      'x11_id', 'x11_owner', 'modal_hint', 'visible', 'workspace')}, flush=True)
        raise
    model = open_overview('workspace')
    assert {row['window'] for row in model['slots']} == desktop_windows | {second}
    survivors = [slot(model, identity) for identity in desktop_windows]
    start_drag(model, second, 2)
    release()
    wait(lambda: window(second)['workspace'] == window(modal)['workspace'] == '2', 'both original roles move together')
    remaining = overview()
    assert workspace() == '1' and [slot(remaining, row['window']) for row in survivors] == survivors
    assert not window(second)['visible'] and not window(modal)['visible'] and active() != modal
    click_workspace(remaining, 2)
    wait(lambda: active() == modal and window(second)['visible'], 'the destination restores the modal group')
    command('close-child', 1)
    wait(lambda: active() == second, 'closing the destination dialog returns focus to its parent')
    record('dropping the exact root moves its real modal group and leaves the source overview open')

    model = open_overview('workspace')
    assert [row['window'] for row in model['slots']] == [second]
    pixels = pixel_check('desktop-two', [('second', slot(model, second), 1)])
    desk.send('key', 'Escape')
    wait(lambda: overview() is None and active() == second, 'Desktop 2 retains its real window focus')
    record('the two desktops expose disjoint window sets in their actual overview frames', pixels=pixels)

    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'second window is minimized on Desktop 2')
    model = open_overview('workspace')
    assert model['slots'][model['selected_slot']]['window'] == second
    desk.send('key', 'Super_L+shift+Left')
    wait(lambda: window(second)['workspace'] == '1' and overview()['selected_slot'] is None,
         'the selected window moves by keyboard and its former scene remains open')
    assert workspace() == '2' and window(second)['minimized']
    click_workspace(overview(), 1)
    assert window(second)['minimized']
    record('keyboard relocation preserves minimization, and the empty workspace strip remains usable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'window-overview-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'shell/Shell.qml',
               *[ROOT/'scripts'/name for name in ('validation_remote.py', 'validation_dock.py',
                  'verify-session-profile.py', 'run-session.py', 'capture.py', 'x11_test_client.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], gpu_validation=False,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  window_backend='x11' if args.xwayland else 'wayland',
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        flags = ['--with-x11'] if args.xwayland else []
        with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                            extra_args=flags) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    exercise(desk, result['window_backend'], record)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert process.returncode == 0
        assert [path_identity(path) for path in references] == original
        record('the private session exits with the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
