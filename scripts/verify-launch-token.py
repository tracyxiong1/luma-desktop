#!/usr/bin/env python3
"""Exercise XDG activation on real Wayland clients and original input."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import select
import subprocess
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from portal_runtime import verify as verify_runtime
from validation import path_identity, wait
from validation_protocols import client_protocols
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
EARLY = 'org.luma.EarlyTokenProbe'
LATE = 'org.luma.LateTokenProbe'
STARTUP = 'org.example.StartupProbe'
BUS = 'org.luma.TokenBusProbe'
SOURCE = 'org.luma.ClientActivationSource'
DESTINATION = 'org.luma.ClientActivationTarget'
spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_probe(build):
    build.mkdir()
    scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
    generated, hashes = [], {}
    for name, path in client_protocols(ROOT, 'xdg-activation', 'xdg-shell').items():
        hashes[path.name] = sha(path)
        source = build/(name+'.c')
        subprocess.run([scanner, 'client-header', path, build/(name+'-client.h')], check=True)
        subprocess.run([scanner, 'private-code', path, source], check=True)
        generated.append(source)
    binary = build/'token-probe'
    command = ['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I'+str(ROOT/'.local/sysroot/usr/include'), '-I'+str(build),
                    ROOT/'tests/clients/launch_token_probe.c', *generated,
                    '-l:libwayland-client.so.0']
    subprocess.run([*command, '-o', binary], check=True)
    subprocess.run([*command, '-shared', '-fPIC', '-o', build/'token-probe.so'], check=True)
    return binary, hashes


def click_window(desk, window_id):
    state = desk.state()
    windows = state['windows']
    index = next(index for index, w in enumerate(windows) if w['id'] == window_id)
    original = windows[index]
    # Wallpaper is rendered behind the desktop independently of its position
    # in the mapped space. Other higher windows can cover the pointer target.
    above = [w for w in windows[index+1:] if w['visible'] and w.get('shell_panel') != 'wallpaper']
    point = next(((x, y)
                  for inset in (35, 12, 4)
                  for x in (original['x']+original['width']-inset, original['x']+inset)
                  for y in (original['y']+original['height']-inset, original['y']+inset)
                  if not any(w['x'] <= x < w['x']+w['width'] and w['y'] <= y < w['y']+w['height']
                             for w in above)), None)
    assert point, f'window {window_id} has an exposed corner'
    x, y = point
    before = state['launch_intents']['focus_choice_generation']
    scale = state['outputs'][0]['scale']
    desk.send('mousemove', round(x*scale), round(y*scale), 'click', 1)
    def selected():
        current = desk.state()
        return (current['launch_intents']['focus_choice_generation'] != before
                and any(w['id'] == window_id and w['active'] for w in current['windows']))
    wait(selected, f'a real click selects window {window_id} as a new choice')


def send_probe_request(directory, command):
    request = directory/'request'
    done = directory/'done'
    done.unlink(missing_ok=True)
    staging = request.with_suffix('.next')
    staging.touch(mode=0o600)
    staging.write_text(command+'\n')
    staging.replace(request)
    try:
        wait(done.is_file, 'the probe completed '+command.split()[0])
    finally:
        request.unlink(missing_ok=True)


def issue_probe_token(directory, serial, source=0, mode='surface'):
    token = directory/'token'
    try:
        send_probe_request(directory, f'issue {source} {serial} {mode}')
        value = token.read_text()
        assert len(value) == 32 and value.isalnum()
        return value
    finally:
        token.unlink(missing_ok=True)


def exercise(desk, binary, owners, record):
    run = desk.run
    base = run.parent
    for app, mode in [(EARLY, 'early'), (LATE, 'late'), (STARTUP, 'startup')]:
        install_fixture_entry(run/'data', app+'.desktop', app, [binary, app, mode], visible=True)
    (run/'data/applications'/(BUS+'.desktop')).write_text(
        f'[Desktop Entry]\nType=Application\nName={BUS}\nDBusActivatable=true\n')
    python = ROOT/'.local/venv/bin/python'
    fixture = ROOT/'tests/clients/dbus_launcher_probe.py'
    output = base/'bus-probe.json'
    (run/'data/dbus-1/services'/(BUS+'.service')).write_text(
        f'[D-BUS Service]\nName={BUS}\nExec="{python}" "{fixture}" {BUS} "{output}" native-token\n')

    def shell():
        return helpers.read(run/'shell-state.json')

    def launched(app):
        return next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                     if row['desktop_id'] == app+'.desktop' and row['pid']), None)

    def choose(app):
        desk.open_launcher()
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', app)
        wait(lambda: [row['desktop_id'] for row in shell().get('filtered_catalog', [])] == [app+'.desktop'],
             'the exact installed token test app')
        desk.send('key', 'Return')

    def start(app):
        choose(app)
        row = wait(lambda: launched(app), 'the registered original Exec process')
        owners[row['pid']] = os.pidfd_open(row['pid'])
        directory = run/'applications'/row['instance']
        wait((directory/'ready').is_file, 'client connected and received the session token')
        wait(lambda: not shell().get('catalog_popup_visible'), 'the original Launcher has closed')
        return directory, row

    def window(app, which):
        return next((w for w in desk.state()['windows']
                     if w['app_id'] == app and w['title'] == 'Launch token '+which and w['visible']), None)

    def actives():
        return {w['id'] for w in desk.state()['windows'] if w['active']}

    note = wait(lambda: desk.window('org.luma.Probe'), 'the original Notes window')
    directory, first = start(EARLY)
    sibling = wait(lambda: window(EARLY, 'sibling'), 'an earlier unrequested window maps')
    assert sibling['pid'] == first['pid'] and not sibling['active']
    record('the original child receives the token and a request for an unmapped toplevel reserves its place')
    (directory/'show-target').touch()
    target = wait(lambda: w if (w := window(EARLY, 'target')) and w['active'] else None,
                  'the exact requested window becomes foreground')
    assert target['pid'] == first['pid'] and target['id'] != sibling['id']
    record('the token selects a later mapped toplevel of the same process')

    click_window(desk, note['id'])
    (directory/'replay').touch()
    wait((directory/'replayed').is_file, 'real Wayland replay round trip')
    assert note['id'] in actives() and sibling['id'] not in actives()
    record('a used token replay on the other window cannot replace a new user choice')
    (directory/'untrusted').touch()
    wait((directory/'untrusted-sent').is_file, 'real client-originated token round trip')
    assert note['id'] in actives() and sibling['id'] not in actives()
    record('a token constructed by the unfocused client without launch authority cannot take focus')

    delayed, second = start(LATE)
    click_window(desk, note['id'])
    (delayed/'request').touch()
    (delayed/'show-target').touch()
    later = wait(lambda: window(LATE, 'target'), 'late target still maps without taking the front')
    assert later['pid'] == second['pid'] and note['id'] in actives() and later['id'] not in actives()
    record('an unused token delivered before a different user choice cannot take foreground later')

    choose(BUS)
    bus_observation = wait(lambda: helpers.read(output), 'the original service receives and uses its token')
    assert [row['method'] for row in bus_observation['tokens']] == ['Activate']
    owners[bus_observation['pid']] = os.pidfd_open(bus_observation['pid'])
    bus_sibling = wait(lambda: window(BUS, 'sibling'), 'the earlier window binds to the verified bus owner')
    wait(lambda: launched(BUS) and not shell().get('catalog_popup_visible'), 'bus invocation and Launcher close')
    assert not bus_sibling['active'] and bus_sibling['pid'] == bus_observation['pid']
    (base/'show-bus-target').touch()
    bus_target = wait(lambda: w if (w := window(BUS, 'target')) and w['active'] else None,
                      'the bus request selects its own later mapped window')
    assert bus_target['pid'] == bus_sibling['pid'] and bus_target['id'] != bus_sibling['id']
    record('cold D-Bus activation refuses a different app ID on the same connection and waits for the exact window bind')

    transient, _ = start(STARTUP)
    wait(lambda: (w := window(STARTUP, 'sibling')) and w['active'], 'the verified startup window has focus')
    (transient/'dismiss').touch()
    wait(lambda: not window(STARTUP, 'sibling'), 'startup window destroyed before the main window maps')
    (transient/'show-target').touch()
    editor = wait(lambda: w if (w := window(STARTUP, 'target')) and w['active'] else None,
                  'the editor replaces the application startup window')
    click_window(desk, editor['id'])
    wait((transient/'button-up').is_file, 'the editor receives the original pointer release')
    (transient/'choose').touch()
    chooser = wait(lambda: w if (w := window(STARTUP, 'chooser')) and w['active'] else None,
                   'a fresh click opens the same process chooser in front')
    assert chooser['client_generation'] != editor['client_generation'] and chooser['pid'] == editor['pid']
    click_window(desk, note['id'])
    (transient/'later').touch()
    late = wait(lambda: window(STARTUP, 'background'), 'the late same-client window appears')
    assert not late['active'] and note['id'] in actives()
    record('startup replacement and a clicked chooser preserve focus until the next user choice')
    trace = (run/'application-authority.jsonl').read_text()
    assert '"activation_token"' not in trace and '"activation-token"' not in trace
    record('the public worker diagnostic omits token values')


def exercise_client_input(desk, binary, owners, record, *, cross_workspace=False, terminal=False):
    run = desk.run
    source_name = 'org.luma.Terminal' if terminal else SOURCE
    for app in (source_name, DESTINATION):
        install_fixture_entry(run/'data', app+'.desktop', app, [binary, app, 'client-input'], visible=True)

    def open_probe(app):
        window = desk.open_app(app, app)
        row = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                                 if row['desktop_id'] == app+'.desktop' and row['pid']), None),
                   app+' registered by the application service')
        assert window['pid'] == row['pid']
        owners[row['pid']] = os.pidfd_open(row['pid'])
        directory = run/'applications'/row['instance']
        wait((directory/'ready').is_file, app+' bound the original Wayland seat')
        return directory, window['id']

    send = send_probe_request
    issue = issue_probe_token

    def active():
        return next((row['id'] for row in desk.state()['windows'] if row['active']), None)

    def window(identity):
        return next((row for row in desk.state()['windows'] if row['id'] == identity), None)

    def workspace():
        return desk.state()['workspaces']['active']

    def workspace_action(label, expected):
        def panel():
            return helpers.read(run/'shell-state.json').get('top_panel', {})

        # Wait for the title from the current client before locating Desktops.
        def current_button():
            current = active()
            state = panel()
            if current and state.get('window') != str(current):
                return None
            return state.get('desktop_button')

        wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'], 'previous popup retired')
        desk.click_panel_control('menu_bar', current_button, 'Desktops button for the current window')

        def menu_target():
            menu = panel()['menu']
            if menu['page'] == 'desktops' and menu['native_focused'] and menu['opening']:
                return next((row for row in menu['actions']
                             if row['name'] == label and row['visible'] and row['enabled']), None)

        # Native focus and the first row can precede layout of later rows.
        # Move first and click once only after the intended item owns hover.
        desk.click_panel_control('menu_bar', lambda: (row := menu_target()) and row['geometry'],
                                 label + ' in the focused workspace menu', popup=True,
                                 hovered=lambda: (row := menu_target()) and row['hovered'])
        wait(lambda: not panel()['menu']['visible'] and workspace() == expected, label+' takes effect')

    def serial(directory, file):
        path = directory/file
        return wait(lambda: int(path.read_text() or '0') if path.is_file() else None,
                    'the original client received '+file)

    def key():
        (source/'key-down').unlink(missing_ok=True)
        (source/'key-up').unlink(missing_ok=True)
        desk.send('key', 'a')
        return tuple(serial(source, file) for file in ('key-down', 'key-up'))

    if cross_workspace:
        workspace_action('New Desktop', '2')
    destination, target_id = open_probe(DESTINATION)
    if cross_workspace:
        assert window(target_id)['workspace'] == '2'
        workspace_action('Switch to Desktop 1', '1')
    source, source_id = open_probe(source_name)
    wait(lambda: active() == source_id, 'the real launch selected the issuing application')

    if terminal:
        def release(letter='n', *, delayed=False, extra=False, logo_first=False):
            for file in ('logo-up', 'key-down', 'key-up'):
                (source/file).unlink(missing_ok=True)
            desk.send('keydown', 'Super_L', 'keydown' if logo_first else 'key', letter)
            if delayed:
                serial(source, 'key-up')
                time.sleep(.35)
            if extra:
                desk.send('key', 'x')
            desk.send('keyup', 'Super_L')
            up = serial(source, 'logo-up')
            if logo_first:
                desk.send('keyup', letter)
            return up

        def fresh_target(owner):
            send(owner, 'replace 1')
            send(owner, 'show 1')
            assert active() == source_id

        for options in (dict(letter='x'), dict(delayed=True), dict(extra=True)):
            rejected = issue(source, release(**options))
            fresh_target(source)
            send(source, f'apply 1 {rejected}')
            assert active() == source_id
        record('a different letter, late modifier release and intervening key cannot present another Terminal')

        for logo_first in (True, False):
            up = release(logo_first=logo_first)
            foreign = issue(destination, up)
            unrelated = issue(source, up, source=1)
            accepted = issue(source, up)
            repeated = issue(source, serial(source, 'key-down'))
            send(source, f'apply 1 {accepted}')  # An already existing role.
            assert active() == source_id
            fresh_target(destination)
            send(destination, f'apply 1 {accepted}')
            assert active() == source_id
            fresh_target(source)
            for rejected in (foreign, unrelated, repeated):
                send(source, f'apply 1 {rejected}')
                assert active() == source_id
            send(source, f'apply 1 {accepted}')
            wait(lambda: any(w['active'] and w['id'] != source_id and w['app_id'] == source_name
                             for w in desk.state()['windows']), 'the new same-client role takes focus')
            send(source, 'replace 1')
            wait(lambda: active() == source_id, 'focus returns to the original terminal')
            fresh_target(source)
            send(source, f'apply 1 {accepted}')
            assert active() == source_id
        record('both release orders share one grant for a new role on the focused Terminal connection only')

        if desk.remote:
            retiring = issue(source, release())
            lease = desk.remote.lease
            desk.remote.close(desk.control)
            desk.remote = RemoteInput(desk.session, run, desk.control)
            assert desk.remote.lease != lease
            wait(lambda: active() == source_id, 'the original Terminal regains focus after reconnecting')
            fresh_target(source)
            send(source, f'apply 1 {retiring}')
            assert active() == source_id
            record('the previous remote input lease cannot present a new Terminal window')
        return

    if cross_workspace:
        def select_source():
            workspace_action('Switch to Desktop 1', '1')
            wait(lambda: active() == source_id, 'original Desktop 1 client resumes focus')

        def landed(identity):
            return workspace() == '2' and active() == identity and window(identity)['visible']

        def other_target():
            return next((w for w in desk.state()['windows']
                         if w['app_id'] == DESTINATION and w['id'] != target_id and w['mapped']), None)

        assert window(source_id)['workspace'] == '1' and not window(target_id)['visible']
        (source/'key-down').unlink(missing_ok=True)
        desk.send('keydown', 'a')
        pressed = issue(source, serial(source, 'key-down'))
        (destination/'held-on-enter').unlink(missing_ok=True)
        send(destination, f'apply 0 {pressed}')
        wait(lambda: landed(target_id), 'the existing recipient becomes active on Desktop 2')
        wait(lambda: (destination/'held-on-enter').is_file()
             and (destination/'held-on-enter').read_text() == '0', 'the new keyboard focus starts with no held source keys')
        desk.send('keyup', 'a')
        (destination/'key-down').unlink(missing_ok=True)
        desk.send('key', 'b')
        serial(destination, 'key-down')
        assert window(source_id)['workspace'] == '1' and window(target_id)['workspace'] == '2'
        record('the same target gains keyboard focus across workspaces and held keys do not enter its seat')

        select_source()
        send(destination, f'apply 0 {pressed}')
        assert workspace() == '1' and active() == source_id
        record('replaying a consumed token cannot switch workspaces')

        waiting = issue(source, key()[0])
        send(destination, f'apply 1 {waiting}')
        assert workspace() == '1' and active() == source_id and other_target() is None
        send(destination, 'show 1')
        later = wait(lambda: w if (w := other_target()) and landed(w['id']) else None,
                     'the exact delayed recipient appears active on Desktop 2')
        assert not window(target_id)['active']
        record('the token waits for the exact recipient to map before changing workspaces')

        send(destination, 'minimize 0')
        wait(lambda: window(target_id)['minimized'] and active() == later['id'], 'the original recipient is minimized in Desktop 2')
        select_source()
        request = issue(source, key()[0])
        send(destination, f'apply 0 {request}')
        wait(lambda: landed(target_id) and not window(target_id)['minimized'], 'the old recipient restores and becomes active')
        record('a fresh token restores a minimized recipient in its original workspace')

        send(destination, 'replace 1')
        select_source()
        superseded = issue(source, key()[0])
        send(destination, f'apply 1 {superseded}')
        workspace_action('Switch to Desktop 2', '2')
        select_source()
        send(destination, 'show 1')
        stale = wait(other_target, 'the revoked recipient still maps on Desktop 2')
        assert stale['id'] != later['id'] and stale['workspace'] == '2' and not stale['active']
        assert workspace() == '1' and active() == source_id
        record('an intervening explicit workspace choice revokes a pending request even after returning to the source')

        send(destination, 'replace 1')
        destroyed = issue(source, key()[0])
        send(destination, f'apply 1 {destroyed}')
        send(destination, 'replace 1')
        send(destination, 'show 1')
        newer = wait(other_target, 'the replacement role can map on Desktop 2')
        assert newer['id'] != stale['id'] and newer['workspace'] == '2'
        assert workspace() == '1' and active() == source_id and not newer['active']
        record('destroying the requested surface leaves its replacement without the previous workspace switch')

        expiring = issue(source, key()[0])
        time.sleep(5.2)
        send(destination, f'apply 0 {expiring}')
        assert workspace() == '1' and active() == source_id
        record('the five-second client input deadline also applies to workspace switches')

        if desk.remote:
            retiring = issue(source, key()[0])
            lease = desk.remote.lease
            retired = desk.remote.close(desk.control)
            desk.remote = RemoteInput(desk.session, run, desk.control)
            assert desk.remote.lease != lease and desk.remote.active['terminal_count'] == retired['terminal_count']
            wait(lambda: active() == source_id, 'source restores on the new remote lease')
            send(destination, f'apply 0 {retiring}')
            assert workspace() == '1' and active() == source_id
            fresh = issue(source, key()[0])
            send(destination, f'apply 0 {fresh}')
            wait(lambda: landed(target_id), 'the new remote lease performs the requested cross-workspace activation')
            record('only a token from the current RFB lease can switch to the exact recipient workspace')
        return

    down, up = key()

    forged = issue(destination, down)
    send(destination, f'apply 0 {forged}')
    assert active() == source_id
    wrong_surface = issue(source, down, source=1)
    send(destination, f'apply 0 {wrong_surface}')
    assert active() == source_id
    entered = issue(source, int((source/'key-enter').read_text()))
    send(destination, f'apply 0 {entered}')
    assert active() == source_id
    record('another connection, an unrelated source surface and a focus-enter serial cannot issue a usable token')

    pressed = issue(source, down)
    repeated = issue(source, up)
    send(destination, f'apply 0 {repeated}')
    assert active() == source_id
    send(destination, f'apply 0 {pressed}')
    wait(lambda: active() == target_id, 'key press issued a token usable by the other client')
    record('one delivered keyboard gesture transfers focus across clients exactly once')

    click_window(desk, source_id)
    send(destination, f'apply 0 {pressed}')
    assert active() == source_id
    record('replaying a consumed token cannot replace a later user choice')

    # GTK may use Ctrl release while the letter is still down or after it.
    # The letter and Ctrl must share one grant even when released apart.
    for control_first, delayed in ((False, True), (False, False), (True, True), (True, False)):
        for file in ('control-up', 'key-down', 'key-up'):
            (source/file).unlink(missing_ok=True)
        desk.send('keydown', 'Control_L', 'keydown' if control_first else 'key', 'o')
        if delayed:
            if not control_first:
                serial(source, 'key-up')
            time.sleep(.35)
        desk.send('keyup', 'Control_L')
        ctrl = issue(source, serial(source, 'control-up'))
        if control_first:
            desk.send('keyup', 'o')
        letter = issue(source, serial(source, 'key-down'))
        stale, current = (ctrl, letter) if delayed else (letter, ctrl)
        send(destination, f'apply 0 {stale}')
        assert active() == source_id
        send(destination, f'apply 0 {current}')
        wait(lambda: active() == target_id, 'the shortcut authorizes one activation')
        click_window(desk, source_id)
    record('prompt Ctrl release shares one shortcut grant in either release order')

    (source/'button-up').unlink(missing_ok=True)
    click_window(desk, source_id)
    released = wait(lambda: int((source/'button-up').read_text() or '0') if (source/'button-up').is_file() else None,
                    'the source received the real pointer release')
    clicked = issue(source, released, mode='omit')
    send(destination, f'apply 1 {clicked}')
    assert active() == source_id
    send(destination, 'show 1')
    delayed_target = wait(lambda: next((w for w in desk.state()['windows']
                                       if w['active'] and w['app_id'] == DESTINATION and w['id'] != target_id), None),
                          'the later mapped recipient window becomes active')
    assert delayed_target['title'] == 'Launch token target'
    record('a delivered pointer release can authorize a later mapped recipient without an explicit source surface')

    click_window(desk, source_id)
    pending = issue(source, key()[0])
    click_window(desk, target_id)
    click_window(desk, source_id)
    send(destination, f'apply 0 {pending}')
    assert active() == source_id
    record('leaving and returning to the issuing window does not revive an unused token')

    expiring = issue(source, key()[0])
    time.sleep(5.2)
    send(destination, f'apply 0 {expiring}')
    assert active() == source_id
    record('an unused client token expires while the source retains focus')

    if desk.remote:
        retiring = issue(source, key()[0])
        lease = desk.remote.lease
        retired = desk.remote.close(desk.control)
        desk.remote = RemoteInput(desk.session, run, desk.control)
        assert desk.remote.lease != lease and desk.remote.active['terminal_count'] == retired['terminal_count']
        wait(lambda: active() == source_id, 'the original source regained focus under the new lease')
        send(destination, f'apply 0 {retiring}')
        assert active() == source_id
        current = issue(source, key()[0])
        send(destination, f'apply 0 {current}')
        wait(lambda: active() == target_id, 'fresh remote input under the replacement lease transfers focus')
        record('an old RFB lease cannot transfer focus after reconnection and a new delivered key can')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--client-input', action='store_true')
    modes.add_argument('--client-workspaces', action='store_true')
    modes.add_argument('--terminal-window', action='store_true')
    args = parser.parse_args()
    if args.headless and not args.remote_input:
        parser.error('--headless requires --remote-input')
    client = args.client_input or args.client_workspaces or args.terminal_window
    suite = 'client-workspace-activation' if args.client_workspaces else 'client-activation' if client else 'launch-token'
    if args.terminal_window:
        suite = 'terminal-window-activation'
    base = ROOT/'.local/verification'/f'{suite}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'tests/clients/launch_token_probe.c', ROOT/'tests/clients/dbus_launcher_probe.py',
               *[ROOT/'scripts'/name for name in ('verify-session-profile.py', 'validation_dock.py',
                 'validation_protocols.py', 'validation_remote.py', 'application_service.py', 'application_dbus.py', 'run-session.py')],
               *[ROOT/'crates/luma-compositor/src'/name for name in
                 ('xdg_activation.rs', 'launch_intents.rs', 'state.rs', 'focus.rs', 'main.rs',
                  'shell_input.rs', 'shell_gestures.rs', 'pointer_focus.rs', 'ime_gate.rs', 'ime_gate/window.rs',
                  'handlers/text_input.rs', 'remote_seat.rs',
                  'control.rs', 'workspaces.rs')]]
    if args.client_workspaces:
        sources.extend(ROOT/'shell'/name for name in ('main.py', 'TopPanel.qml', 'WorkspaceMenu.qml'))
    hashes = {str(path.relative_to(ROOT)): sha(path) for path in sources}
    result = dict(passed=False, checks=[], source_sha256=hashes, suite=suite, remote=args.remote_input)
    owners = {}
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in paths]

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        binary, result['protocol_sha256'] = build_probe(base/'build')
        result['probe_sha256'] = sha(binary)
        result['shared_probe_sha256'] = sha(base/'build/token-probe.so')
        flags = ['--headless'] if args.headless else []
        if args.profile:
            flags.extend(['--profile', args.profile])
        with helpers.launch(run, home, None, remote=args.remote_input, extra_args=flags,
                            extra_env={'XDG_DATA_DIRS': str(base/'empty-system-data'),
                                       'PYTHONPATH': str(verify_runtime())}) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    if client:
                        exercise_client_input(desk, binary, owners, record, cross_workspace=args.client_workspaces,
                                              terminal=args.terminal_window)
                    else:
                        exercise(desk, binary, owners, record)
                except Exception:
                    state = control.state()['state']
                    result['failure'] = {key: state[key] for key in ('launch_intents', 'windows', 'applications', 'workspaces')}
                    raise
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert len(owners) == (2 if client else 4)
        assert all(select.select([fd], [], [], 3)[0] for fd in owners.values())
        assert [path_identity(path) for path in paths] == reference
        assert all(sha(ROOT/path) == expected for path, expected in hashes.items())
        record('all original clients stop with the private session and the reference display stays intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        for fd in owners.values():
            os.close(fd)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
