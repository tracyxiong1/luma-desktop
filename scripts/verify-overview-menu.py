#!/usr/bin/env python3
"""Open both overviews through the real Desktops menu."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
launch_probe = common['overview_helpers'].launch_probe
Accessibility = common['accessibility_helpers'].Accessibility
WINDOWS = 'Window Overview'
APPLICATION = 'Application Overview'


def exercise(desk, a11y, record):
    run, state, send = desk.run, desk.state, desk.send
    def active():
        return next((row['id'] for row in state()['windows'] if row['active']), None)

    def ui():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def menu():
        return ui().get('menu', {})

    def opened():
        view = menu()
        return view.get('visible') and view.get('native_focused') and view.get('opening')

    def point(rect):
        panel = next(row for row in state()['windows'] if row.get('shell_panel') == 'menu_bar')
        scale = state()['outputs'][0]['scale']
        return (round((panel['x']+rect['x']+rect['width']/2)*scale),
                round((panel['y']+rect['y']+rect['height']/2)*scale))

    def header():
        return point(wait(lambda: ui().get('desktop_button'), 'real Desktops button'))

    def item(name):
        return next((row for row in menu().get('actions', []) if row['name'] == name and row['visible']), None)

    def click_latched(name):
        send('mousemove', *header(), 'click', 1)
        wait(opened, 'actual native menu latches')
        row = wait(lambda: value if (value := item(name)) and value['enabled'] else None, name)
        send('mousemove', *point(row['geometry']), 'click', 1)

    def overview():
        return state().get('overview')

    send('mousemove', *header(), 'click', 1)
    wait(opened, 'actual menu opens on the empty desktop')
    wait(lambda: (row := item(APPLICATION)) and not row['enabled'],
         'application overview is disabled when there is no application')
    row = wait(lambda: value if (value := item(WINDOWS)) and value['enabled'] else None, WINDOWS)
    send('mousemove', *point(row['geometry']), 'click', 1)
    view = wait(overview, 'empty single-workspace overview opens')
    assert view['scope'] == 'workspace' and view['windows'] == 0 and view['selection'] is None
    wait(lambda: not menu().get('visible'), 'empty overview closes the original menu')
    send('key', 'Escape')
    wait(lambda: overview() is None, 'Escape dismisses the empty overview')
    record('an empty desktop offers window overview and disables the application option')

    first, second = launch_probe(desk, 'wayland')
    app = first['id']

    def action(scope, actor):
        view = wait(lambda: view if (view := overview()) and view['scope'] == scope
                    and not menu().get('visible') and active() == app else None,
                    'exact overview scope with the original app focused')
        name = 'show_window_overview' if scope == 'workspace' else 'show_application_overview'
        reply = wait(lambda: value if (value := helpers.read(run/'shell-state.json')
                     .get('workspace_actions', {}).get('last') or {}).get('event') == 'reply'
                     and value.get('action', {}).get('operation') == name else None,
                     'core replies to the actual menu action')
        assert reply['actor'] == actor and reply['status'] == 'accepted' and reply['consumed']
        assert reply['action_state'] == 'applied' and view['selection']['name'] == 'Thumbnail probe 0'
        if scope == 'application':
            assert view['windows'] == 2 and reply['action']['window'] == str(app)
        assert not state()['dock_keyboard']['active']
        send('key', 'Escape')
        wait(lambda: overview() is None and active() == app, 'overview closes and original focus remains')
        return dict(reply=reply, overview=view)

    activate_window_menu(desk.control, run, app, send)
    wait(lambda: active() == app, 'first fixture is the original focus for this menu')
    click_latched(WINDOWS)
    record('a real latched menu click opens workspace overview and Escape retains the original application',
           **action('workspace', 'input'))

    send('mousemove', *header(), 'mousedown', 1)
    wait(lambda: opened() and menu()['pointer_gesture'], 'original header press opens native drag-through menu')
    target = wait(lambda: value if (value := item(APPLICATION)) and value['enabled'] else None, APPLICATION)
    send('mousemove', *point(target['geometry']))
    wait(lambda: menu().get('focused_action') == APPLICATION, 'physical pointer highlights the original menu item')
    send('mouseup', 1)
    record('header press and drag-through release opens only the original application overview',
           **action('application', 'pointer_menu_release'))

    send('key', 'Super_L+F2')
    wait(lambda: state()['dock_keyboard']['panel'] == 'menu_bar' and ui().get('desktop_focused'),
         'real keyboard shortcut lends focus to the menu bar')
    send('key', 'Down')
    wait(opened, 'Down opens the actual Desktops popup')
    for name in ('Show Desktop', WINDOWS):
        send('key', 'Tab')
        wait(lambda: menu().get('focused_action') == name, f'keyboard focuses {name}')
    send('key', 'space')
    record('keyboard menu entry restores borrowed focus before showing the overview', **action('workspace', 'input'))

    if a11y:
        a11y.press('Desktops menu', 'push button')
        wait(opened, 'native accessibility opens the actual menu')
        a11y.press(APPLICATION, 'push button')
        record('native AT-SPI opens the original application overview',
               **action('application', 'native_accessibility'))

    send('mousemove', *header(), 'click', 1)
    wait(opened, 'open original menu before withdrawing its target')
    entry = wait(lambda: value if (value := item(APPLICATION)) and value['enabled'] else None, APPLICATION)
    send('mousemove', *point(entry['geometry']), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'original item is held')
    launch = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                              if row['pid'] == first['pid']), None), 'managed original fixture')
    (run/'applications'/launch['instance']/'command.json').write_text(
        json.dumps(dict(sequence=1, operation='close', window=0)))
    wait(lambda: not any(row['id'] == app and row['mapped'] for row in state()['windows']),
         'the original menu subject has withdrawn')
    wait(lambda: not menu().get('visible') or not (item(APPLICATION) or {}).get('enabled'),
         'the original application entry becomes unavailable')
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'paired release drains')
    assert overview() is None
    send('key', 'Escape')
    wait(lambda: not menu().get('visible'), 'old menu closes')
    activate_window_menu(desk.control, run, second['id'], send)
    wait(lambda: active() == second['id'], 'fresh original focus')
    click_latched(APPLICATION)
    view = wait(overview, 'fresh menu request opens')
    assert view['windows'] == 1 and view['selection']['name'] == 'Thumbnail probe 1'
    record('withdrawn menu subject cannot retarget its held action, and a fresh selection works',
           surviving_overview=view)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'overview-menu-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'shell'/name for name in ('WorkspaceMenu.qml', 'TopPanel.qml',
               'Shell.qml', 'main.py', 'workspace_actions.py')], ROOT/'tests/clients/atspi_probe.py',
               ROOT/'tests/clients/dock_thumbnail_probe.py', *[ROOT/'scripts'/name for name in
               ('verify-overview-accessibility.py', 'verify-window-overview.py', 'verify-session-profile.py',
                'verify-shell-accessibility.py', 'validation_dock.py', 'validation_remote.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], remote=args.remote_input, source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                a11y = None if remote else Accessibility(session, run)
                try:
                    if a11y:
                        wait(lambda: a11y.request('locate'), 'actual Shell AT-SPI registration')
                    exercise(desk, a11y, record)
                finally:
                    if a11y:
                        a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == original
        record('the private session exits with the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
