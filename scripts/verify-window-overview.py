#!/usr/bin/env python3
"""Exercise real window overview frames and input in an isolated session."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu, open_window_menu, window_control_point
from validation_remote import RemoteInput
from validation_wallpaper import dim_overview_wallpaper, filled, near
from x11_test_client import X11Windows


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('session_helpers', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
APP = 'org.luma.DockThumbnailProbe'
PALETTES = (((213, 44, 74), (232, 125, 56)),
            ((46, 115, 197), (32, 159, 127)),
            ((127, 58, 194), (214, 180, 62)))


def launch_probe(desk, backend):
    fixture = ROOT/'tests/clients/dock_thumbnail_probe.py'
    argv = [ROOT/'.local/venv/bin/python', fixture]
    app_id = APP
    if backend == 'x11':
        argv += ['-platform', 'xcb']
        app_id = fixture.name
    install_fixture_entry(desk.run.parent/'profile/data', APP+'.desktop', 'Thumbnail Probe',
                          argv, visible=True, app_ids=[app_id])
    desk.open_app('Thumbnail Probe', app_id, desktop_id=APP+'.desktop')

    def grouped_windows():
        rows = [w for w in desk.state()['windows']
                if w['app_id'] == app_id and w['mapped'] and w['backend'] == backend
                and (w.get('buffer') or {}).get('width') and w['application']]
        return rows if len(rows) == 2 and rows[0]['application'] == rows[1]['application'] else None

    return sorted(wait(grouped_windows, 'both painted windows belong to the identified application'),
                  key=lambda w: w['title'])


def create_workspace(desk, *, after_activation=None, indicator=None):
    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
    if after_activation is None:
        desk.click(bar, wait(lambda: panel().get('desktop_button'), 'native Desktops button'))
    else:
        # A new application title can move Desktops under the previous
        # Window button. Wait for that app's actual frame before clicking.
        def presented_header():
            ui = panel()
            swapped = ui.get('swapped_header', {})
            if str(swapped.get('window')) == str(after_activation) and (
                    swapped.get('x') == ui['window_button']['x']):
                return ui.get('desktop_button')

        wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'], 'previous Dock popup closes')
        desk.click_panel_control('menu_bar', presented_header, 'Desktops in the activated window header')
    wait(lambda: panel().get('menu', {}).get('native_focused'), 'actual workspace menu focus')

    def presented_action():
        bounds = desk.control.request('metrics').get('shell_popup_geometry')
        if not bounds:
            return None
        for row in panel()['menu']['actions']:
            if row['name'] != 'New Desktop' or not row['visible'] or not row['enabled']:
                continue
            box = row['geometry']
            if all(bounds[k] <= bar[k] + box[k] and
                   bar[k] + box[k] + box[size] <= bounds[k] + bounds[size]
                   for k, size in [('x', 'width'), ('y', 'height')]):
                if indicator is not None:
                    # The trusted sharing indicator is above even grabbed
                    # menus. Aim at the widest exposed span of the row.
                    banner = indicator()
                    if not banner:
                        return None
                    y = bar['y'] + box['y'] + box['height']/2 - bar['geometry_offset']['y']
                    if banner['y'] <= y < banner['y'] + banner['height']:
                        left, right = box['x'], box['x'] + box['width']
                        x = banner['x'] - bar['x'] + bar['geometry_offset']['x']
                        start, end = max(((left, min(x, right)), (max(left, x + banner['width']), right)),
                                         key=lambda span: span[1] - span[0])
                        if end - start < 2:
                            return None
                        return dict(box, x=start, width=end-start)
                return box
    if after_activation is None:
        action = wait(presented_action, 'new desktop item inside the committed popup')
        desk.click(bar, action)
    else:
        def hovered():
            menu = panel()['menu']
            return menu['native_focused'] and menu['page'] == 'desktops' and any(
                row['name'] == 'New Desktop' and row['hovered'] for row in menu['actions'])

        try:
            desk.click_panel_control('menu_bar', presented_action, 'pointer over the presented New Desktop item',
                                     popup=True, hovered=hovered)
        except AssertionError:
            # Teardown closes the menu and overwrites the live Shell state.
            menu = panel()['menu']
            metrics = desk.control.request('metrics')
            sample = dict(page=menu['page'], focused=menu['native_focused'], focused_action=menu['focused_action'],
                          items=[row for row in menu['actions'] if row['name'] == 'New Desktop' or row['hovered']],
                          popup=metrics.get('shell_popup_geometry'), owner=bar['id'],
                          pointer_window=metrics.get('pointer_window'), grabbed=metrics.get('pointer_grabbed'),
                          pressed=metrics.get('pointer_buttons_pressed'))
            (desk.run.parent/'desktop-action-timeout.json').write_text(json.dumps(sample, indent=2)+'\n')
            raise
    wait(lambda: not panel()['menu']['visible'] and desk.state()['workspaces']['active'] == '2',
         'new Desktop 2 becomes active')


def exercise_dock_action_hover(desk, backend, record):
    """Cross Close without clicking it, then confirm the final action by keyboard."""
    if desk.remote:
        desk.remote.configure_output(960, 600, 1.25)
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.25, 'fractional output applied')
    first, second = (w['id'] for w in launch_probe(desk, backend))
    activate_window_menu(desk.control, desk.run, second, desk.send, operation='minimize')
    activate_window_menu(desk.control, desk.run, first, desk.send)
    path = []

    def cross_actions(chosen):
        def menu():
            menus = helpers.read(desk.run/'shell-state.json')['switcher_ui']['window_menus']
            return next((m for m in menus if m['visible'] and m['native_focused']
                         and any(i['window'] == str(second) for i in m['items'])), None)

        assert chosen['window'] == str(second) and chosen['focused']
        opening = wait(menu, 'the same application menu is focused')['opening']

        def action(name):
            current = menu()
            if not current:
                return None
            assert current['opening'] == opening
            if name == 'pin':
                return current.get('options_action', current['pin_action'])
            return next((c for c in current['state_controls']
                         if c['window'] == str(second) and c['operation'] == name), None)

        def target(name):
            item = action(name)
            if not item or not item['in_view'] or not item['popup_geometry']['enabled']:
                return None
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            if not popup or popup['height'] != round(menu()['desktop_action_toggle']['pageHeight']):
                return None
            return window_control_point(item, None, popup, desk.state()['outputs'][0]['scale'])

        for name in ('pin', 'close', 'application_overview'):
            position = wait(lambda: target(name), f'visible {name} in the presented menu')
            desk.send('mousemove', *position)
            wait(lambda: (c := action(name)) and c['focused'] and c.get('hovered', True),
                 f'pointer moves the focus to {name}')
            path.append(dict(action=name, position=position))

    reply = activate_window_menu(desk.control, desk.run, second, desk.send,
                                 operation='application_overview', inspect_action=cross_actions)
    assert reply['window_action']['action_state'] == 'applied'
    model = wait(lambda: desk.control.request('metrics')['overview'], 'Return opens application overview')
    assert model['scope'] == 'application' and {row['window'] for row in model['slots']} == {first, second}
    assert model['slots'][model['selected_slot']]['window'] == second
    desk.send('key', 'Return')
    wait(lambda: any(w['id'] == second and w['active'] and not w['minimized'] for w in desk.state()['windows']),
         'the selected window restores')
    record('Return follows the last hover across Pin and Close, keeping both original windows', path=path)


def exercise(desk, backend, record):
    run = desk.run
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
        def keys_released():
            metrics = desk.control.request('metrics')
            keys = metrics['system_keys']
            return (metrics['keyboard_pressed_count'] == keys['physical_keys'] == keys['consumed_keys']
                    == keys['pending_prefix'] == 0)

        wait(keys_released, 'the opening chord releases without leaving keys in the seat')
        return model

    def reopen_during_status_withdrawal():
        def shown_status():
            return next((w['id'] for w in desk.state()['windows']
                         if w.get('shell_panel') == 'overview' and w['mapped'] and w['visible']), None)

        status = wait(shown_status, 'the actual Qt overview status surface is mapped')
        desk.send('mousemove', *point(window(status)), 'click', 3)

        def release_receipt():
            ledger = desk.control.request('metrics')['shell_input']
            last = ledger['last'] or {}
            return ledger if last.get('code') == 0x111 and last.get('state') == 0 else None

        original_ledger = wait(release_receipt, 'the status panel received a real pointer pair')
        pid = desk.session['shell_pid']
        held = False
        try:
            os.kill(pid, signal.SIGSTOP)
            try:
                wait(lambda: Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].startswith('T '),
                     'the isolated Shell is stopped before its status withdrawal')
                desk.send('key', 'Escape')
                wait(lambda: overview() is None, 'Core closes overview before the status surface unmaps')
                assert window(status)['mapped']
                desk.send('keydown', 'Super_L')
                held = True
                wait(lambda: desk.control.request('metrics')['system_keys']['pending_prefix'] == 1,
                     'Core retains the fresh Super press while the status surface is still mapped')
            finally:
                os.kill(pid, signal.SIGCONT)

            wait(lambda: (w := window(status)) is None or not w['mapped'],
                 'the Qt status surface withdraws while Super is still held')
            metrics = desk.control.request('metrics')
            assert metrics['system_keys']['pending_prefix'] == 1
            ledger = metrics['shell_input']
            last = ledger['last'] or {}
            assert last.get('surface') != original_ledger['last']['surface']
            assert ledger['revoked'] >= original_ledger['revoked'] + 2
            desk.send('key', 'F9')
            next_scene = wait(overview, 'the fresh F9 completes the shortcut across status withdrawal')
            assert next_scene['scope'] == 'workspace'
        finally:
            if held:
                desk.send('keyup', 'Super_L')
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'the reopen shortcut releases cleanly')
        return next_scene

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
                background = dim_overview_wallpaper(filled(image.size).getpixel((x, y)))
                pixel = image.getpixel((x, y))
                # Older sealed builds paint the same solid color across the overview.
                if pixel != image.getpixel((10, 10)) and not near(pixel, background, tolerance=3):
                    return None
            return actual
        return wait(expected_frame, 'actual composited pixels for '+name)

    note = wait(lambda: next((w['id'] for w in desk.state()['windows']
                             if w['title'] == 'Luma Notes' and w['visible']), None), 'Notes is visible')
    desktop_windows = {note}
    if backend == 'x11':
        desktop_windows.add(wait(lambda: next((w['id'] for w in desk.state()['windows']
                            if w['title'] == 'Luma X11 Probe' and w['visible']), None), 'GTK X11 probe is visible'))
    probes = launch_probe(desk, backend)
    first, second = (w['id'] for w in probes)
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
    reply = activate_window_menu(desk.control, run, second, desk.send, operation='application_overview')
    assert reply['window_action']['action_state'] == 'applied'
    model = wait(overview, 'the selected background application opens its overview from the Dock')
    assert model['scope'] == 'application' and {row['window'] for row in model['slots']} == {first, second}
    assert model['slots'][model['selected_slot']]['window'] == second
    pixels = pixel_check('dock-application-overview',
                         [('first', slot(model, first), 0), ('second', slot(model, second), 1)])

    # Keep the first sample satisfying each original wait. A card press is
    # consumed by the overview before it reaches the pointer handle.
    idle = dict(pointer_buttons_pressed=0, pointer_internal_pressed_count=0,
                keyboard_pressed_count=0, keyboard_forwarded_pressed_count=0)
    card_input = {}

    def card_metrics(phase):
        metrics = desk.control.request('metrics')
        card_input[phase] = {key: metrics[key] for key in idle}
        return metrics

    desk.send('mousemove', *point(slot(model, first)), 'mousedown', 1)
    wait(lambda: card_metrics('held')['pointer_buttons_pressed'] == 1,
         'the existing Dock overview card receives the press')
    assert card_input['held'] == dict(idle, pointer_buttons_pressed=1), card_input
    held = overview()
    command('open-root', 0)
    new_window = wait(lambda: next((row for row in desk.state()['windows']
                                    if row['title'] == 'Thumbnail probe 2' and row['mapped']
                                    and row['application'] == probes[0]['application']
                                    and (row.get('buffer') or {}).get('width')), None),
                      'the launched application registers and paints its new window')
    assert overview()['slots'] == model['slots']
    desk.send('mousemove', *point(slot(model, second)), 'mouseup', 1)
    updated = wait(lambda: view if (view := card_metrics('released')['overview']) and
                   any(row['window'] == new_window['id'] for row in view['slots']) else None,
                   'the live overview adds the new window after the pointer gesture ends')
    assert card_input['released'] == idle, card_input
    assert {row['window'] for row in updated['slots']} == {first, second, new_window['id']}
    assert updated['slots'][updated['selected_slot']]['window'] == held['slots'][held['selected_slot']]['window']
    new_pixels = pixel_check('dock-application-overview-new-window',
                             [('new', slot(updated, new_window['id']), 2)])
    command('close', 2)
    wait(lambda: (view := overview()) and view['slots'][-1]['window'] is None,
         'closing the added window withdraws its card')
    assert slot(overview(), first) == slot(updated, first)
    assert slot(overview(), second) == slot(updated, second)
    record('a new application window joins the current Dock overview after the held gesture ends',
           pixels=new_pixels, before=model['slots'], after=updated['slots'], card_input=card_input)

    desk.send('key', 'Escape')
    wait(lambda: overview() is None and active() == note and helpers.read(run/'qt-ime.json').get('focused'),
         'canceling the Dock application overview restores the original Notes focus')
    assert notes_text() == 'q'
    record('the Dock opens the background application overview and Escape preserves the original editor', pixels=pixels)

    model = open_overview('workspace')
    original_ids = {row['window'] for row in model['slots']}
    command('open-root', 0)

    def new_workspace_card():
        view = overview()
        return next((row for row in view['slots'] if row['window'] not in original_ids), None) if view else None

    added = wait(new_workspace_card, 'a new window joins workspace overview without reopening it')
    assert window(added['window'])['title'] == 'Thumbnail probe 2'
    new_pixels = pixel_check('workspace-overview-new-window', [('new', added, 2)])
    command('close', 3)
    wait(lambda: not any(row['window'] == added['window'] for row in overview()['slots']),
         'the new window leaves the workspace overview when it closes')
    record('workspace overview updates its live windows without closing or disturbing the source editor',
           pixels=new_pixels)
    model = reopen_during_status_withdrawal()
    record('status withdrawal retires its pointer receipts and preserves the new physical shortcut')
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

    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'the same second window is minimized before the pointer case')
    activate_window_menu(desk.control, run, first, desk.send)
    try:
        reply = activate_window_menu(desk.control, run, second, desk.send,
                                     operation='application_overview', pointer=True)
    except AssertionError as error:
        if not desk.remote:
            try:
                def position(*args):
                    data = subprocess.check_output(['xdotool', *args], env=desk.env, text=True, timeout=2)
                    fields = dict(line.split('=', 1) for line in data.splitlines() if '=' in line)
                    return int(fields['X']), int(fields['Y'])

                pointer = position('getmouselocation', '--shell')
                origin = position('getwindowgeometry', '--shell', str(desk.session['host_window']))
                local = pointer[0] - origin[0], pointer[1] - origin[1]
                error.add_note(f'X11 pointer {pointer}, host origin {origin}, local pointer {local}')
            except Exception as probe_error:
                error.add_note(f'Unable to read X11 pointer: {type(probe_error).__name__}')
        try:
            capture(desk.session['display'], desk.session['xauthority'], run/'dock-overview-failure.png',
                    desk.session['host_window'])
        except Exception as probe_error:
            error.add_note(f'Unable to capture Dock: {type(probe_error).__name__}')
        raise
    assert reply['window_action']['action_state'] == 'applied'
    model = wait(overview, 'a real Dock menu click opens the minimized window’s application overview')
    assert model['scope'] == 'application' and {row['window'] for row in model['slots']} == {first, second}
    assert model['slots'][model['selected_slot']]['window'] == second
    desk.send('key', 'Return')
    wait(lambda: overview() is None and active() == second and not window(second)['minimized'],
         'the selected minimized window restores from the Dock overview')
    record('a Dock menu click opens the application overview and restores its selected minimized window')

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

    single = open_overview('workspace')
    desk.send('key', 'Super_L+Right')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'single-workspace chord releases')
    assert overview() == single and active() == second
    desk.send('key', 'Insert')
    created = wait(lambda: model if (model := overview()) and [row['workspace'] for row in model['workspace_targets']]
                   == [1, 2] else None, 'Insert creates a workspace in the open overview')
    assert created['slots'][created['selected_slot']]['window'] == single['slots'][single['selected_slot']]['window']
    assert active() == second and desk.state()['workspaces']['active'] == '1'
    record('Insert adds a workspace target while overview keeps the source desktop and selected window')
    destination = next(row for row in created['workspace_targets'] if row['workspace'] == 2)
    desk.send('mousemove', *point(destination), 'click', 1)
    wait(lambda: overview() is None and desk.state()['workspaces']['active'] == '2',
         'the new workspace is immediately selectable')
    empty = open_overview('workspace')
    assert not empty['slots'] and empty['selected_slot'] is None
    assert [row['workspace'] for row in empty['workspace_targets']] == [1, 2]
    desk.send('key', 'Super_L+Left')
    wait(lambda: overview() is None and desk.state()['workspaces']['active'] == '1' and active() == second,
         'the keyboard switches from empty overview to the surviving window on Desktop 1')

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

    app_overview = open_overview('application')
    desk.send('key', 'Super_L+Control_L+Right')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'modified chord releases')
    assert overview() == app_overview and workspace() == '1' and active() == second
    desk.send('key', 'Super_L+Right')
    wait(lambda: overview() is None and workspace() == '2' and active() is None,
         'application overview can switch to the empty neighbor')
    desk.send('keydown', 'Super_L', 'key', 'F9')
    try:
        wait(lambda: (view := overview()) and not view['slots'], 'open the empty overview while holding Super')
        desk.send('key', 'Right')
        wait(lambda: overview() is None and workspace() == '1' and active() == second,
             'the original Super press can wrap to Desktop 1 from overview')
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: (metrics := desk.control.request('metrics'))['keyboard_pressed_count'] ==
         metrics['system_keys']['physical_keys'] == metrics['system_keys']['consumed_keys'] == 0,
         'switching workspaces drains the same physical chord')
    assert window(second)['workspace'] == '1'
    record('Super+arrow switches workspaces from either overview scope, wraps and restores destination focus')

    model = open_overview('workspace')
    preview = start_drag(model, second, 2)
    assert workspace() == '1' and window(second)['workspace'] == '1'
    desk.send('key', 'Super_L+Right')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'drag-time chord releases')
    assert (view := overview()) and view['drag'] == preview and workspace() == '1'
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
    record('the lifted card retains its drop target through a workspace shortcut, and Escape cancels the move',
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
    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'the original second window is minimized')
    start_drag(open_overview('workspace'), second, 2)
    release()
    wait(lambda: window(second)['workspace'] == '2' and window(second)['minimized'],
         'the minimized window moves to Desktop 2')
    desk.send('key', 'Escape')
    wait(lambda: overview() is None, 'window overview closes before opening the application overview')
    activate_window_menu(desk.control, run, note, desk.send)

    def open_dock_app_overview(identity, *, pointer=False):
        reply = activate_window_menu(desk.control, run, identity, desk.send,
                                     operation='application_overview', pointer=pointer)
        assert reply['window_action']['action_state'] == 'applied'
        view = wait(overview, 'the Dock application overview opens across workspaces')
        assert {row['window']: row['workspace'] for row in view['slots']} == {replacement: 1, second: 2}, view
        assert view['slots'][view['selected_slot']]['window'] == identity
        return view

    model = open_dock_app_overview(second)
    wait(lambda: ((desk.state().get('overview') or {}).get('selection') or {}).get('workspace') == '2',
         'the selected window exposes its workspace label')
    paint = pixel_check('dock-overview-across-workspaces',
                        [('first', slot(model, replacement), 2), ('second', slot(model, second), 1)])

    def workspace_badges(filename='dock-overview-workspace-badges.png'):
        image = capture(desk.session['display'], desk.session['xauthority'],
                        run/filename, desk.session['host_window'])
        result = []
        for identity, workspace in ((replacement, 1), (second, 2)):
            card = slot(model, identity)
            left, top = card['x'] + card['width'] - 28, card['y'] + 8

            def pixel(x, y):
                return image.getpixel((round((left+x)*scale), round((top+y)*scale)))

            background, first, center = pixel(2, 2), pixel(6, 4), pixel(9, 4)
            if not (max(background) < 45 and min(center) > 205
                    and (first == background if workspace == 1 else min(first) > 205)):
                return None
            result.append(dict(workspace=workspace, background=background, glyph=[first, center]))
        return result

    badges = wait(workspace_badges, 'both cards paint their own workspace number before pointer selection')

    def hover_card(identity, desktop):
        desk.send('mousemove', *point(slot(model, identity)))

        def selected():
            view = overview()
            summary = (desk.state().get('overview') or {}).get('selection') or {}
            if (view and view['slots'][view['selected_slot']]['window'] == identity
                    and summary.get('workspace') == desktop):
                return summary
            return None

        selection = wait(selected, 'pointer hover selects the card and publishes its destination desktop')
        assert workspace() == '1' and active() == note and window(second)['minimized']
        return selection

    hovered = [hover_card(replacement, '1'), hover_card(second, '2')]
    assert workspace() == '1' and active() == note
    desk.send('key', 'Escape')
    wait(lambda: overview() is None and workspace() == '1' and active() == note,
         'Escape leaves the source workspace and editor focused')
    record('the Dock previews the same application across desktops without leaving the source workspace',
           pixels=paint, slots=model['slots'], hovered=hovered, badges=badges)

    open_dock_app_overview(second)
    desk.send('key', 'Return')
    wait(lambda: overview() is None and workspace() == '2' and active() == second
         and not window(second)['minimized'], 'Enter switches desktops and restores the exact selected window')
    model = open_dock_app_overview(replacement, pointer=True)
    desk.send('mousemove', *point(slot(model, replacement)), 'click', 1)
    wait(lambda: overview() is None and workspace() == '1' and active() == replacement,
         'clicking the card switches to the original source window')
    record('keyboard and pointer confirmation go to the selected desktop and activate the original window')

    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    activate_window_menu(desk.control, run, replacement, desk.send)
    wait(lambda: window(second)['minimized'] and active() == replacement,
         'the other desktop keeps the minimized original and the source window stays active')
    model = open_overview('application')
    assert {row['window']: row.get('workspace') for row in model['slots']} == {replacement: 1, second: 2}, model
    assert model['slots'][model['selected_slot']]['window'] == replacement
    application_paint = pixel_check('application-overview-across-workspaces',
                                    [('first', slot(model, replacement), 2), ('second', slot(model, second), 1)])
    application_badges = wait(lambda: workspace_badges('application-overview-workspace-badges.png'),
                              'application shortcut paints both workspace numbers')
    desk.send('key', 'End')
    wait(lambda: (target := (desk.state().get('overview') or {}).get('selection'))
         and target['window'] == str(second) and target['workspace'] == '2',
         'keyboard selection names the exact minimized window and its other desktop')
    assert workspace() == '1' and active() == replacement and window(second)['minimized']
    desk.send('key', 'Return')
    wait(lambda: overview() is None and workspace() == '2' and active() == second
         and not window(second)['minimized'], 'application shortcut restores the exact window on Desktop 2')
    record('the application shortcut includes other desktops, paints workspace badges and restores the original window',
           pixels=application_paint, badges=application_badges)

    activate_window_menu(desk.control, run, second, desk.send)
    desk.send('key', 'Super_L+Shift_L+Left')
    wait(lambda: window(second)['workspace'] == '1', 'the test window returns to Desktop 1')
    desk.send('key', 'Super_L+Left')
    wait(lambda: workspace() == '1', 'the remaining workspace tests continue on Desktop 1')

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

    def shell_keyboard(panel):
        borrowed = desk.state()['dock_keyboard']
        return borrowed if borrowed['active'] and borrowed['panel'] == panel else None

    for panel, shortcut in (('dock', 'F6'), ('menu_bar', 'F2')):
        desk.send('key', f'Super_L+{shortcut}')
        borrowed = wait(lambda: shell_keyboard(panel), f'{panel} borrows the live keyboard')
        assert borrowed['return_window'] == second
        model = open_overview('application')
        assert [row['window'] for row in model['slots']] == [second]
        assert not desk.state()['dock_keyboard']['active'] and active() == second
        desk.send('key', 'Escape')
        wait(lambda: overview() is None and active() == second, f'{panel} handoff returns to the same app')
        record(f'application overview from the focused {panel} preserves the exact return window')

    menu, opened, _ = open_window_menu(desk.control, run, second, desk.send)
    desk.send('key', 'Super_L+F9')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'the popup chord has released')
    assert overview() is None and menu()['opening'] == opened['opening'] and shell_keyboard('dock')
    desk.send('key', 'Escape')
    wait(lambda: not menu(), 'the original Dock menu closes on Escape')
    if shell_keyboard('dock'):
        desk.send('key', 'Escape')
        wait(lambda: not shell_keyboard('dock'), 'the Dock releases the keyboard after the menu closes')
    wait(lambda: active() == second, 'the original window regains focus after dismissing the menu')
    record('an open Dock window menu retains focus and authority when the overview chord is pressed')

    def minimize_from_dock():
        activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
        wait(lambda: window(second)['minimized'] and shell_keyboard('dock'),
             'Dock retains the keyboard after minimizing the last window')

    minimize_from_dock()
    desk.send('key', 'Super_L+F10')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'the rejected chord has released')
    assert overview() is None and shell_keyboard('dock') and window(second)['minimized']
    model = open_overview('workspace')
    assert model['slots'][model['selected_slot']]['window'] == second and not desk.state()['dock_keyboard']['active']
    assert window(second)['minimized']
    desk.send('key', 'Return')
    wait(lambda: overview() is None and active() == second and not window(second)['minimized'],
         'confirming the Dock handoff restores the exact last window')
    record('workspace overview opens directly from Dock and restores the last minimized window on confirmation')

    minimize_from_dock()
    model = open_overview('workspace')
    assert model['slots'][model['selected_slot']]['window'] == second and window(second)['minimized']
    desk.send('key', 'Super_L+shift+Left')
    wait(lambda: window(second)['workspace'] == '1' and overview()['selected_slot'] is None,
         'the selected window moves by keyboard and its former scene remains open')
    assert workspace() == '2' and window(second)['minimized']
    click_workspace(overview(), 1)
    assert window(second)['minimized']
    record('keyboard relocation preserves minimization, and the empty workspace strip remains usable')


def exercise_workspace_drop_creation(desk, backend, record):
    first, moved = (row['id'] for row in launch_probe(desk, backend))
    activate_window_menu(desk.control, desk.run, first, desk.send)
    scale = desk.state()['outputs'][0]['scale']

    def overview():
        return desk.control.request('metrics')['overview']

    def point(rect):
        return (round((rect['x'] + rect['width']/2) * scale),
                round((rect['y'] + rect['height']/2) * scale))

    def workspaces():
        return desk.state()['workspaces']

    def lift():
        desk.send('key', 'Super_L+F9')
        original = wait(overview, 'workspace overview opens with a single desktop')
        assert not original['workspace_targets'] and not original.get('create_workspace_targets')
        x, y = point(next(card for card in original['slots'] if card['window'] == moved))
        desk.send('mousemove', x, y, 'mousedown', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
             'the original card receives a physical press')
        desk.send('mousemove', x + 20, y)
        lifted = wait(lambda: view if (view := overview()) and view.get('create_workspace_targets') else None,
                      'lifting a card reveals a new workspace drop target')
        assert lifted['slots'] == original['slots']
        target, = lifted['create_workspace_targets']
        desk.send('mousemove', *point(target))
        preview = wait(lambda: drag if (drag := overview()['drag']) and drag['create_workspace'] else None,
                       'the hovered drop target offers to create a workspace')
        assert preview['window'] == moved and len(workspaces()['entries']) == 1
        return target

    target = lift()
    desk.send('key', 'Escape', 'mouseup', 1)
    wait(lambda: overview() is None and desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'Escape retires the held drop and its release')
    assert len(workspaces()['entries']) == 1
    assert next(row['workspace'] for row in desk.state()['windows'] if row['id'] == moved) == '1'
    record('Escape and the old release preserve the source workspace and window', target=target)

    target = lift()
    x, y = point(target)
    edge = round((target['x'] + 1) * scale)

    def highlighted_frame():
        image = capture(desk.session['display'], desk.session['xauthority'],
                        desk.run/'create-workspace-drop.png', desk.session['host_window'])
        border, mark = image.getpixel((edge, y)), image.getpixel((x, y))
        return (border, mark) if border[1] > 210 and mark[0] > 210 else None

    pixels = wait(highlighted_frame, 'the new workspace target renders its plus and drop highlight')
    desk.send('mouseup', 1)
    created = wait(lambda: view if (view := overview()) and
                   any(row['workspace'] == 2 for row in view['workspace_targets']) else None,
                   'dropping creates one new workspace in the running overview')
    assert workspaces()['active'] == '1' and len(workspaces()['entries']) == 2
    assert next(row['workspace'] for row in desk.state()['windows'] if row['id'] == moved) == '2'
    desk.send('mousemove', *point(next(row for row in created['workspace_targets'] if row['workspace'] == 2)),
              'click', 1)
    wait(lambda: overview() is None and workspaces()['active'] == '2'
         and any(row['id'] == moved and row['active'] for row in desk.state()['windows']),
         'the created workspace focuses the original moved window')
    record('dropping on plus creates the destination and moves the original window in one gesture',
           target=target, pixels=pixels)


def exercise_workspace_keyboard_creation(desk, backend, record):
    first, moved = (row['id'] for row in launch_probe(desk, backend))
    activate_window_menu(desk.control, desk.run, moved, desk.send, operation='minimize')
    activate_window_menu(desk.control, desk.run, first, desk.send)

    def overview():
        return desk.control.request('metrics')['overview']

    def window(identity):
        return next(row for row in desk.state()['windows'] if row['id'] == identity)

    def workspace_ids():
        return [row['id'] for row in desk.state()['workspaces']['entries']]

    def open_selected():
        desk.send('key', 'Super_L+F9')
        view = wait(overview, 'workspace overview opens for keyboard selection')
        for _ in range(len(view['slots'])):
            previous = view['selected_slot']
            selected = view['slots'][previous]
            if selected['window'] == moved:
                return selected
            desk.send('key', 'Tab')
            view = wait(lambda: scene if (scene := overview()) and scene['selected_slot'] != previous else None,
                        'Tab selects the next live window')
        raise AssertionError('The original minimized window is missing from overview')

    desk.send('key', 'Super_L+F10')
    app = wait(overview, 'application overview opens for the focused application')
    assert app['scope'] == 'application'
    desk.send('key', 'Shift_L+Insert', 'key', 'Tab')
    wait(lambda: overview()['selected_slot'] != app['selected_slot'], 'application overview accepts navigation')
    assert workspace_ids() == ['1'] and window(moved)['workspace'] == '1'
    desk.send('key', 'Escape')
    wait(lambda: overview() is None, 'application overview closes')

    selected = open_selected()
    scale = desk.state()['outputs'][0]['scale']
    desk.send('mousemove', round((selected['x'] + selected['width']/2)*scale),
              round((selected['y'] + selected['height']/2)*scale), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
         'the selected window receives a real press')
    desk.send('key', 'Shift_L+Insert')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
         'the creation chord releases while the original press is held')
    assert workspace_ids() == ['1'] and window(moved)['workspace'] == '1'
    desk.send('key', 'Escape', 'mouseup', 1)
    wait(lambda: overview() is None and desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'Escape consumes the original press without creating a workspace')
    record('the shortcut preserves workspace membership in application overview and during a held card press')

    open_selected()
    assert window(moved)['minimized'] and window(first)['active']
    desk.send('key', 'Shift_L+Insert')
    wait(lambda: overview() and workspace_ids() == ['1','2'] and window(moved)['workspace'] == '2',
         'Shift+Insert creates a workspace and moves the selected window')
    assert desk.state()['workspaces']['active'] == '1' and window(first)['active']
    assert window(first)['workspace'] == '1' and window(moved)['minimized']
    desk.send('key', 'Super_L+Right')
    wait(lambda: overview() is None and desk.state()['workspaces']['active'] == '2',
         'the new workspace can be reached by keyboard')
    open_selected()
    desk.send('key', 'Return')
    wait(lambda: overview() is None and window(moved)['active'] and not window(moved)['minimized'],
         'keyboard confirmation restores the same minimized window on the new desktop')
    record('Shift+Insert creates a workspace for the selected minimized window and preserves the source focus')


def exercise_keyboard_close(desk, backend, record):
    first, second = launch_probe(desk, backend)
    launch = wait(lambda: next((row for row in helpers.read(desk.run/'application-service-state.json').get('launches', [])
                              if row['desktop_id'] == APP+'.desktop' and row['pid'] == second['pid']), None),
                  'the close test finds the real application process')
    directory = desk.run/'applications'/launch['instance']
    mode = directory/'overview-close-mode'
    events = directory/'overview-close-events.jsonl'
    mode.write_text('refuse')

    def overview():
        return desk.control.request('metrics')['overview']

    def live(identity):
        return next((row for row in desk.state()['windows'] if row['id'] == identity and row['mapped']), None)

    def receipts():
        return [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []

    def selected_window(view):
        return view['slots'][view['selected_slot']]['window']

    def select_second():
        view = wait(overview, 'the real overview opens')
        for _ in view['slots']:
            if selected_window(view) == second['id']:
                return view['slots'][view['selected_slot']]
            previous = view['selected_slot']
            desk.send('key', 'Tab')
            view = wait(lambda: current if (current := overview()) and current['selected_slot'] != previous else None,
                        'Tab selects a different original window')
        raise AssertionError('The exact second window is missing from overview')

    def keys_released():
        state = desk.control.request('metrics')['system_keys']
        return state['physical_keys'] == state['pending_prefix'] == state['consumed_keys'] == 0

    activate_window_menu(desk.control, desk.run, second['id'], desk.send, operation='minimize')
    activate_window_menu(desk.control, desk.run, first['id'], desk.send)
    desk.send('keydown', 'Super_L', 'key', 'F9', 'key', 'w', 'keyup', 'Super_L')
    target = select_second()
    assert live(second['id'])['minimized'] and not receipts()
    # RFB receives the shifted keysym. A lowercase w asks XKB to lower the level.
    desk.send('key', 'Super_L+Shift_L+W' if desk.remote else 'Super_L+Shift_L+w')
    wait(keys_released, 'the modified chord releases')
    assert (unchanged := overview()) and selected_window(unchanged) == second['id'] and not receipts()
    scale = desk.state()['outputs'][0]['scale']
    desk.send('mousemove', round((target['x'] + target['width']/2)*scale),
              round((target['y'] + target['height']/2)*scale), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'the card has a physical press')
    desk.send('key', 'Super_L+w')
    wait(keys_released, 'the guarded close chord releases')
    assert overview() and live(second['id'])['minimized'] and not receipts()
    desk.send('key', 'Escape', 'mouseup', 1)
    wait(lambda: overview() is None and desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'the original card press drains after cancellation')
    record('an opening chord, an extra modifier and a held overview card cannot request close')

    desk.send('key', 'Super_L+F9')
    select_second()
    desk.send('key', 'Super_L+w')
    expected = [dict(window=second['title'], refused=True)]
    wait(lambda: receipts() == expected, 'a fresh shortcut sends the selected client a normal close request')
    wait(lambda: overview() is None and live(second['id'])['active'] and live(second['id'])['visible'],
         'a refusing client remains open and focused on the same original window')
    assert not live(second['id'])['minimized'] and live(first['id'])
    record('a minimized selected window can refuse the ordinary close request after restoring', events=expected)

    mode.write_text('accept')
    desk.send('key', 'Super_L+F10')
    select_second()
    desk.send('key', 'Super_L+w')
    expected.append(dict(window=second['title'], refused=False))
    wait(lambda: receipts() == expected and live(second['id']) is None and overview() is None,
         'accepting the close removes only the selected window')
    wait(keys_released, 'the close chord leaves no claimed key behind')
    assert live(first['id']) and live(first['id'])['pid'] == first['pid']
    record('the foreground application overview closes only the selected window', events=expected)


def exercise_dual(desk, backend, record):
    run = desk.run
    state = desk.state

    def outputs():
        return state()['outputs']

    def overview():
        return desk.control.request('metrics')['overview']

    def active():
        return next((w['id'] for w in state()['windows'] if w['active']), None)

    def window(identity):
        return next(w for w in state()['windows'] if w['id'] == identity)

    def workspace():
        return state()['workspaces']['active']

    def slot(model, identity):
        return next(row for row in model['slots'] if row['window'] == identity)

    def target(model, output, destination=2):
        return next(row for row in model['workspace_targets']
                    if row['workspace'] == destination and row['output'] == output)

    def open_scope(scope):
        assert overview() is None
        desk.send('key', 'Super_L+F9' if scope == 'workspace' else 'Super_L+F10')
        view = wait(overview, f'{scope} overview opens')
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'the opening keys have released')
        assert view['scope'] == scope
        return view

    def host_point(output_name, x, y):
        offset = 0
        for output in outputs():
            width, height = output['physical_width'], output['physical_height']
            if output['name'] != output_name:
                offset += width
                continue
            sx = (x-output['x'])*output['scale']
            sy = (y-output['y'])*output['scale']
            px, py = {0: (sx, sy), 90: (width-sy, sx), 180: (width-sx, height-sy),
                      270: (sy, height-sx)}[output['rotation']]
            return offset+round(px), round(py)
        raise AssertionError(f'Output {output_name} is absent')

    def point(row, dx=0, dy=0):
        return host_point(row['output'], row['x']+row['width']/2+dx, row['y']+row['height']/2+dy)

    def screenshot(name):
        return capture(desk.session['display'], desk.session['xauthority'], run/f'{name}.png',
                       desk.session['host_window'])

    def colors(image, row, palette, window_id):
        original = window(window_id)
        fit = min((row['width']-6)/original['width'], (row['height']-6)/original['height'])
        dx = original['width']*fit/4
        marker = -original['height']*fit*0.375
        observed = [image.getpixel(point(row, -dx)), image.getpixel(point(row, dx)),
                    image.getpixel(point(row, -dx, marker))]
        return observed if observed == [*PALETTES[palette], (44, 43, 36)] else None

    def samples(name, rows):
        def matching():
            image = screenshot(name)
            values = [colors(image, row, palette, identity) for row, palette, identity in rows]
            return values if all(values) else None
        return wait(matching, f'presented window pixels for {name}')

    def drag_to(model, identity, destination_output, destination_point, workspace_target=None):
        desk.send('mousemove', *point(slot(model, identity)), 'mousedown', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
             'compositor has the real drag press')
        desk.send('mousemove', *destination_point)
        return wait(lambda: drag if (view := overview()) and (drag := view['drag'])
                    and drag['window'] == identity and drag['output'] == destination_output
                    and drag['target'] == workspace_target and not drag['create_workspace'] else None,
                    'drag ghost acquires the exact destination')

    def start_drag(model, identity, destination_output):
        return drag_to(model, identity, destination_output, point(target(model, destination_output)), 2)

    def release():
        desk.send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
             'the real release is processed')

    def display_outline(name, destination=None):
        def painted():
            image = screenshot(name)
            samples = {}
            for row in outputs():
                display = row['name']
                x, y, width, height = (row[key] for key in ('x', 'y', 'width', 'height'))
                points = [(x+1, y+height/2), (x+width-2, y+height/2),
                          (x+width/2, y+1), (x+width/2, y+height-2)]
                colors = [image.getpixel(host_point(display, sx, sy)) for sx, sy in points]
                samples[display] = colors
                outline = [green > 220 and blue > 160 and red < 115 for red, green, blue in colors]
                if not all(pixel == (display == destination) for pixel in outline):
                    return None
            return samples
        return wait(painted, f'only the eligible display shows the drop outline ({name})')

    def drop_on_display(model, identity, destination):
        output = next(row for row in outputs() if row['name'] == destination)
        before = slot(model, identity)
        focus = active()
        desktop = workspace()
        original = window(identity)
        drag = drag_to(model, identity, destination,
                       host_point(destination, output['x']+output['width']/2, output['y']+output['height']/2))
        label = f'{model["scope"]}-display-drop-{destination}'
        outline = display_outline(label, destination)
        assert drag['display_target']
        assert slot(overview(), identity) == before and window(identity)['x'] == original['x']
        release()
        def moved():
            view = overview()
            return view if view and slot(view, identity)['output'] == destination else None
        view = wait(moved, 'dropping onto the other display moves the original window and card')
        current = window(identity)
        assert output['x'] <= current['x'] < output['x']+output['width'], current
        assert current['workspace'] == original['workspace'] and current['minimized'] == original['minimized']
        assert workspace() == desktop and active() == focus and view['scope'] == model['scope']
        assert view['drag'] is None
        assert model['slots'].index(before) == view['slots'].index(slot(view, identity))
        cleared = display_outline(f'{label}-released')
        record('the target screen draws an outline only during an eligible display drop',
               output=destination, scope=model['scope'], before=outline, after=cleared)
        return view

    def output_change(endpoint, **values):
        desk.remote.sequence += 1
        code, _, body = desk.remote.http(endpoint, dict(lease=desk.remote.lease,
                                          sequence=desk.remote.sequence, **values))
        assert code == 202, body

    if desk.remote:
        desk.remote.configure_output(1280, 720, 1.25)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 1600, 900)
    expected_scale = 1.25 if desk.remote else 1
    wait(lambda: len(rows := outputs()) == 2 and rows[0]['scale'] == expected_scale
         and rows[0]['physical_width'] == 800 and rows[1]['scale'] == 1.5, 'mixed-DPI virtual output')
    left, right = (row['name'] for row in outputs())
    source, peer = launch_probe(desk, backend)
    first, second = source['id'], peer['id']
    activate_window_menu(desk.control, run, second, desk.send)
    second_window = window(second)
    sx, sy = host_point(left, second_window['x']+35, second_window['y']+15)
    desk.send('mousemove', sx, sy, 'mousedown', 1, 'sleep', '.10',
              'mousemove', sx+30, sy, 'sleep', '.12', 'mousemove', 955, 215, 'mouseup', 1)
    def on_secondary():
        output = outputs()[1]
        current = window(second)
        fitted = output['x'] <= current['x'] and current['x']+current['width'] <= output['x']+output['width']
        buffer = (current.get('buffer') or {}).get('width', 0)
        return current if fitted and current['visible'] and (backend == 'x11' or buffer > current['width']) else None
    moved = wait(on_secondary, 'real window and its buffer settle on secondary')
    activate_window_menu(desk.control, run, first, desk.send)
    wait(lambda: active() == first, 'the left test window is focused')

    view = open_scope('application')
    assert view['outputs'] == [left, right] and {row['window'] for row in view['slots']} == {first, second}
    one, two = slot(view, first), slot(view, second)
    assert one['output'] == left and two['output'] == right
    frames = samples('independent-output-cards', [(one, 0, first), (two, 1, second)])
    record('both displays present the live window assigned to them in one overview', pixels=frames,
           secondary_buffer=moved['buffer'])

    def painted_selection(identity, display_number):
        observed = {}

        def painted():
            model = overview()
            selected = model['slots'][model['selected_slot']] if model and model['selected_slot'] is not None else None
            summary = state().get('overview', {}).get('selection')
            observed.update(selected=selected, summary=summary)
            if not selected or selected['window'] != identity:
                return None
            title = window(identity)['title']
            observed['title'] = title
            if not summary or summary['display'] != display_number or summary['name'] != title:
                return None
            row = selected
            x, y = host_point(row['output'], row['x'] + 1, row['y'] + row['height']/2)
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            color = image.getpixel((x, y))
            observed.update(sample=(x, y), border=color)
            return dict(window=identity, display=display_number, geometry=row, border=color) if color[2] > 230 else None

        try:
            return wait(painted, f'the selected window is painted on display {display_number}')
        except AssertionError as error:
            error.add_note(repr(observed))
            raise

    assert [row['window'] for row in view['slots']] == [first, second]
    desk.send('key', 'End')
    last = painted_selection(second, 2)

    def resize_canvas(height):
        if desk.remote:
            desk.remote.configure_output(1280, height * 4 // 5, 1.25)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], 1600, height)
        try:
            wait(lambda: len(rows := outputs()) == 2 and all(
                row['physical_height'] == height and row['configuration_id'] == row['presented_configuration_id']
                for row in rows), 'the mixed-scale canvas presents the new height')
        except AssertionError as error:
            fields = ('name', 'physical_height', 'configuration_id', 'presented_configuration_id')
            error.add_note(repr([{key: output[key] for key in fields} for output in outputs()]))
            fields = ('id', 'title', 'backend', 'width', 'height', 'layout_pending')
            error.add_note(repr([{key: window[key] for key in fields} for window in state()['windows']
                                 if window['layout_pending']]))
            raise

    resize_canvas(700)
    compact = painted_selection(second, 2)
    assert compact['geometry'] != last['geometry']
    desk.send('key', 'Home')
    initial = painted_selection(first, 1)
    resize_canvas(900)
    painted_selection(first, 1)
    assert active() == first
    record('Home and End select the first and last live windows across a dual-output resize',
           first=initial, last=last, resized_selection=compact)

    launch = wait(lambda: next((item for item in helpers.read(run/'application-service-state.json').get('launches', [])
                              if item['desktop_id'] == APP+'.desktop' and item['pid'] == source['pid']), None),
                  'real fixture process directory')
    directory = run/'applications'/launch['instance']
    (directory/'command.json').write_text(json.dumps(dict(sequence=1, operation='paint', window=1, palette=2)))
    frames = samples('secondary-repaint', [(one, 0, first), (two, 2, second)])
    desk.send('key', 'Right')
    wait(lambda: (model := overview()) and model['slots'][model['selected_slot']]['window'] == second,
         'Right selects the other display')
    desk.send('key', 'Return')
    wait(lambda: overview() is None and active() == second, 'Return activates the selected secondary window')
    view = open_scope('application')
    desk.send('mousemove', *point(slot(view, first)), 'click', 1)
    wait(lambda: overview() is None and active() == first, 'click activates the actual primary window')
    record('secondary repaint is independent and keyboard and pointer each select the exact card on the other output',
           pixels=frames)

    create_workspace(desk)
    desk.send('key', 'Super_L+Left')
    wait(lambda: workspace() == '1', 'actual shortcut returns to Desktop 1')
    activate_window_menu(desk.control, run, second, desk.send)
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: window(second)['workspace'] == '2', 'the secondary window moves to Desktop 2')
    activate_window_menu(desk.control, run, first, desk.send)
    wait(lambda: workspace() == '1' and active() == first and not window(second)['visible'],
         'the other workspace retains the secondary window invisibly')
    app_view = open_scope('application')
    assert slot(app_view, second)['output'] == right and not window(second)['minimized']
    drop_on_display(app_view, second, left)
    assert not window(second)['visible'] and not window(second)['minimized']
    desk.send('key', 'Escape')
    wait(lambda: overview() is None and active() == first, 'Escape preserves focus on Desktop 1')
    record('a live window on a background desktop moves across displays without appearing on the current desktop')

    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    wait(lambda: window(second)['minimized'] and window(second)['workspace'] == '2',
         'the secondary window remains minimized on Desktop 2')
    activate_window_menu(desk.control, run, first, desk.send)
    wait(lambda: workspace() == '1' and active() == first, 'the primary window has source focus')

    view = open_scope('workspace')
    assert len(view['workspace_targets']) == 4
    drag = drag_to(view, first, right, point(target(view, right, 1)))
    assert not drag.get('display_target')
    display_outline('active-workspace-chip')
    release()
    assert slot(overview(), first) == slot(view, first) and window(first)['workspace'] == '1'
    view = drop_on_display(view, first, right)
    drop_on_display(view, first, left)
    desk.send('key', 'Escape')
    wait(lambda: overview() is None and active() == first, 'the original overview returns to its active window')
    record('workspace overview distinguishes a display drop from the active workspace chip',
           window=first, outputs=[right, left], workspace=window(first)['workspace'])

    activate_window_menu(desk.control, run, second, desk.send, operation='application_overview')
    app_view = wait(overview, 'Dock overview opens for the application on both desktops and displays')
    placements = {row['window']: (row['output'], row['workspace']) for row in app_view['slots']}
    assert placements == {first: (left, 1), second: (left, 2)}, placements
    app_view = drop_on_display(app_view, second, right)
    assert slot(app_view, second)['output'] == right and window(second)['minimized']
    assert not window(second)['visible'] and not window(second)['layout_pending']
    record('dragging a minimized background card changes only its restore display', window=second)
    app_view = drop_on_display(app_view, first, right)
    app_view = drop_on_display(app_view, first, left)
    assert slot(app_view, second)['output'] == right and window(second)['minimized']
    record('application overview moves the original window between displays and stays open',
           window=first, outputs=[right, left], workspace=window(first)['workspace'])
    hovered = []
    for identity, display, destination in ((first, 1, '1'), (second, 2, '2')):
        desk.send('mousemove', *point(slot(app_view, identity)))
        selection = painted_selection(identity, display)
        caption = state()['overview']['selection']
        assert caption['workspace'] == destination
        assert workspace() == '1' and active() == first and window(second)['minimized']
        hovered.append(dict(**selection, workspace=destination))
    desk.send('key', 'Return')
    wait(lambda: overview() is None and workspace() == '2' and active() == second
         and not window(second)['minimized'], 'confirmation restores the original secondary window on Desktop 2')
    assert on_secondary(), 'the restored window appears on the assigned output'
    desk.send('key', 'Super_L+Shift_L+Left')
    wait(lambda: window(second)['workspace'] == '1', 'the original secondary window returns to Desktop 1')
    activate_window_menu(desk.control, run, first, desk.send)
    wait(lambda: workspace() == '1' and active() == first, 'the primary focus is restored before the drag checks')
    record('Dock hover crosses both displays without moving focus and confirmation restores the minimized window',
           placements=placements, hovered=hovered)

    view = open_scope('workspace')
    assert len(view['workspace_targets']) == 4

    if desk.remote:
        left_output = outputs()[0]
        left_center = host_point(left, left_output['x']+left_output['width']/2,
                                 left_output['y']+left_output['height']/2)
        drag = drag_to(view, second, left, left_center)
        assert drag['display_target']
        before_rotation = display_outline('display-drop-before-rotation', left)
        output_change('/output/secondary/rotation', rotation=90)
        def rotated():
            model = overview()
            return model if model and model['drag'] is None and outputs()[1]['rotation'] == 90 else None
        view = wait(rotated, 'right rotates and invalidates the held display drop on the unchanged left')
        cleared = display_outline('display-drop-cancelled-by-rotation')
        desk.send('mousemove', *left_center)
        release()
        assert workspace() == '1' and window(second)['workspace'] == '1' and overview() is not None
        assert slot(overview(), second)['output'] == right
        upright = samples('right-rotated', [(slot(view, second), 2, second)])
        record('secondary rotation cancels the old gesture and preserves the correctly oriented live preview',
               pixels=upright, before=before_rotation, after=cleared)

    view = overview()
    surviving = slot(view, second)
    ghost = start_drag(view, first, right)
    assert not ghost.get('display_target')
    display_outline('inactive-workspace-chip')
    assert window(first)['workspace'] == '1'
    tile_left, tile_right = target(view, left), target(view, right)
    def visible_on_destination():
        image = screenshot('cross-output-drag')
        live = colors(image, ghost, 0, first)
        borders = [image.getpixel(point(tile, -tile['width']/2+1)) for tile in (tile_left, tile_right)]
        return dict(pixels=live, borders=borders) if live and borders[0][1] < 120 and borders[1][1] > 220 else None
    drawn = wait(visible_on_destination, 'ghost and highlight move to the display under the pointer')
    release()
    wait(lambda: window(first)['workspace'] == '2', 'physical cross-output release transfers the original window')
    view = overview()
    assert workspace() == '1' and slot(view, second) == surviving and not window(first)['visible']
    assert all(row['window'] != first for row in view['slots'])
    record('a live cross-display drag moves the original window to the target workspace', **drawn)

    if desk.remote:
        start_drag(view, second, left)
        output_change('/output/secondary', connected=False)
        def migrated():
            model = overview()
            return model if model and model['outputs'] == [left] and model['drag'] is None \
                and slot(model, second)['output'] == left else None
        view = wait(migrated, 'unplug cancels the drag and redisplays the original window on the remaining output')
        desk.send('mousemove', *point(target(view, left)))
        release()
        assert window(second)['workspace'] == '1'
        frames = samples('secondary-withdrawn', [(slot(view, second), 2, second)])
        live = [row['window'] for row in view['slots'] if row['window'] is not None]
        assert second in live and first not in live and len(live) < len(view['slots'])
        desk.send('key', 'End')
        last_remaining = painted_selection(live[-1], 1)
        desk.send('key', 'Home')
        first_remaining = painted_selection(live[0], 1)
        output_change('/output/secondary', connected=True)
        view = wait(lambda: model if (model := overview()) and model['outputs'] == [left, right]
                    and outputs()[1]['rotation'] == 90 else None, 'replug publishes a fresh rotated board')
        assert view['drag'] is None and slot(view, second)['output'] == left
        record('unplug and replug retain the original window, rebuild the output scene and revoke the old release',
               pixels=frames, endpoints_after_unplug=dict(first=first_remaining, last=last_remaining, live=live))

    desktop_one_focus = active()
    desk.send('mousemove', *point(target(view, right)), 'click', 1)
    wait(lambda: overview() is None and workspace() == '2' and active() == first,
         'the secondary workspace strip switches and focuses the moved original window')
    final = open_scope('workspace')
    assert slot(final, first)['output'] == left, final
    record('clicking the secondary strip switches workspaces while the moved window keeps its own display')
    desk.send('key', 'Super_L+Left')
    wait(lambda: overview() is None and workspace() == '1' and active() == desktop_one_focus,
         'the keyboard switches back and restores the original focus in the mixed-scale session')
    assert window(first)['workspace'] == '2' and window(second)['workspace'] == '1'
    assert [output['name'] for output in outputs()] == [left, right]
    record('the workspace chord closes both overview boards without moving windows or reconfiguring outputs')

    if desk.remote:
        activate_window_menu(desk.control, run, second, desk.send, operation='move_to_other_display')
        wait(on_secondary, 'the original window moves back to the rotated secondary output')
        activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
        wait(lambda: window(second)['minimized'], 'the secondary window is minimized before display changes')
        activate_window_menu(desk.control, run, first, desk.send)
        activate_window_menu(desk.control, run, second, desk.send, operation='application_overview')
        app_view = wait(overview, 'the Dock application overview opens on both displays')
        assert slot(app_view, second)['output'] == right
        painted_selection(second, 2)

        def hold_card(model):
            desk.send('mousemove', *point(slot(model, second)), 'mousedown', 1)
            wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
                 'the original overview card press is held')
            return state()['overview']['revision']

        def release_over_card(model):
            desk.send('mousemove', *point(slot(model, second)))
            release()
            assert overview() is not None and active() == first and workspace() == '2'
            assert window(second)['minimized'] and window(second)['workspace'] == '1'

        before_rotation = hold_card(app_view)
        output_change('/output/secondary/rotation', rotation=0)
        wait(lambda: outputs()[1]['rotation'] == 0 and state()['overview']['revision'] != before_rotation,
             'rotation publishes a new Dock overview layout while the physical press stays held')
        rotated_selection = painted_selection(second, 2)
        release_over_card(overview())

        before_unplug = hold_card(overview())
        output_change('/output/secondary', connected=False)
        wait(lambda: (model := overview()) and model['outputs'] == [left]
             and slot(model, second)['output'] == left and state()['overview']['revision'] != before_unplug,
             'unplug migrates the selected Dock card to the remaining display')
        migrated_selection = painted_selection(second, 1)
        release_over_card(overview())
        caption = state()['overview']['selection']
        assert caption['workspace'] == '1' and caption['minimized']
        desk.send('key', 'Return')
        wait(lambda: overview() is None and active() == second and workspace() == '1'
             and not window(second)['minimized'], 'fresh confirmation restores the same window on the remaining display')
        record('Dock overview preserves the selected window and discards pressed cards across rotation and unplug',
               rotated=rotated_selection, migrated=migrated_selection, destination=caption['workspace'])

        output_change('/output/secondary', connected=True)
        wait(lambda: [output['name'] for output in outputs()] == [left, right],
             'the secondary display returns before the window withdrawal check')
        activate_window_menu(desk.control, run, second, desk.send, operation='move_to_other_display')
        wait(on_secondary, 'the original second window returns to the secondary display')

    activate_window_menu(desk.control, run, second, desk.send, operation='minimize')
    wait(lambda: window(second)['minimized'] and window(second)['workspace'] == '1',
         'the secondary window is minimized on Desktop 1')
    activate_window_menu(desk.control, run, first, desk.send)
    activate_window_menu(desk.control, run, second, desk.send, operation='application_overview')
    with_two = wait(overview, 'the Dock overview presents the source and minimized destination')
    survivor = slot(with_two, first)
    assert survivor['output'] == left and slot(with_two, second)['output'] == right
    desk.send('mousemove', *point(slot(with_two, second)), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
         'the original secondary card receives a physical press')
    (directory/'command.json').write_text(json.dumps(dict(sequence=2, operation='close', window=1)))

    def withdrawn():
        model = overview()
        if (model and model['selected_slot'] is not None
                and not any(row['id'] == second for row in state()['windows'])
                and any(row['window'] is None for row in model['slots'])
                and model['slots'][model['selected_slot']]['window'] == first):
            return model
        return None

    remaining = wait(withdrawn, 'the original card disappears and the primary selection survives')
    assert slot(remaining, first) == survivor
    selection = painted_selection(first, 1)
    assert state()['overview']['selection']['workspace'] == '2'
    desk.send('mousemove', *point(survivor))
    release()
    assert overview() == remaining and active() == first and workspace() == '2'
    desk.send('click', 1)
    wait(lambda: overview() is None and active() == first and workspace() == '2',
         'only a fresh click confirms the surviving card on the primary display')
    record('Dock overview retires a withdrawn secondary card without moving or activating its neighboring window',
           selection=selection, before=with_two['slots'], after=remaining['slots'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--dual-output', action='store_true')
    scope.add_argument('--drag-create-workspace', action='store_true')
    scope.add_argument('--keyboard-create-workspace', action='store_true')
    scope.add_argument('--keyboard-close', action='store_true')
    scope.add_argument('--dock-action-hover', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'window-overview-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'shell/Shell.qml',
               *[ROOT/'scripts'/name for name in ('validation_remote.py', 'validation_dock.py',
                  'verify-session-profile.py', 'run-session.py', 'capture.py', 'x11_test_client.py',
                  'validation_wallpaper.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], gpu_validation=False,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  window_backend='x11' if args.xwayland else 'wayland',
                  dual_output=args.dual_output,
                  drag_create_workspace=args.drag_create_workspace,
                  keyboard_create_workspace=args.keyboard_create_workspace,
                  keyboard_close=args.keyboard_close,
                  dock_action_hover=args.dock_action_hover,
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        product, bundle, launch = ROOT, None, helpers.launch
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        flags = ['--with-x11'] if args.xwayland else []
        flags += ['--profile', bundle['profile'] if bundle else args.profile]
        if args.dual_output:
            flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
            if not args.remote_input:
                flags += ['--max-output-size', '3200x2400']
        with launch(run, home, base/'profile', remote=args.remote_input,
                    extra_args=flags) as (process, session):
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    if args.dual_output:
                        exercise_dual(desk, result['window_backend'], record)
                    elif args.drag_create_workspace:
                        exercise_workspace_drop_creation(desk, result['window_backend'], record)
                    elif args.keyboard_create_workspace:
                        exercise_workspace_keyboard_creation(desk, result['window_backend'], record)
                    elif args.keyboard_close:
                        exercise_keyboard_close(desk, result['window_backend'], record)
                    elif args.dock_action_hover:
                        exercise_dock_action_hover(desk, result['window_backend'], record)
                    else:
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
