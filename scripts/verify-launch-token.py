#!/usr/bin/env python3
"""Exercise session-issued XDG activation on two real Wayland toplevels."""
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
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
EARLY = 'org.luma.EarlyTokenProbe'
LATE = 'org.luma.LateTokenProbe'
BUS = 'org.luma.TokenBusProbe'
spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_probe(build):
    build.mkdir()
    scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
    generated, hashes = [], {}
    protocols = ROOT/'.local/qt-sdk/share/qt6/wayland/protocols'
    for name, filename in [('xdg-activation', 'xdg-activation-v1.xml'), ('xdg-shell', 'xdg-shell.xml')]:
        path = protocols/name/filename
        hashes[filename] = sha(path)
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


def exercise(desk, binary, owners, record):
    run = desk.run
    base = run.parent
    for app, mode in [(EARLY, 'early'), (LATE, 'late')]:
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
        state = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'), 'Launcher geometry')
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        desk.click(dock, state)
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'Launcher actual focus')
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

    def return_to_notes():
        state = desk.state()
        original = next(w for w in state['windows'] if w['id'] == note['id'])
        others = [w for w in state['windows'] if w['id'] != note['id'] and w['visible']]
        inset = 35
        x, y = next((x, y)
                    for x in (original['x']+original['width']-inset, original['x']+inset)
                    for y in (original['y']+original['height']-inset, original['y']+inset)
                    if not any(w['x'] <= x < w['x']+w['width'] and w['y'] <= y < w['y']+w['height']
                               for w in others))
        before = state['launch_intents']['focus_choice_generation']
        scale = state['outputs'][0]['scale']
        desk.send('mousemove', round(x*scale), round(y*scale), 'click', 1)
        wait(lambda: note['id'] in actives()
             and desk.state()['launch_intents']['focus_choice_generation'] != before,
             'a real click selects the original Notes window as a new choice')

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

    return_to_notes()
    (directory/'replay').touch()
    wait((directory/'replayed').is_file, 'real Wayland replay round trip')
    assert note['id'] in actives() and sibling['id'] not in actives()
    record('a used token replay on the other window cannot replace a new user choice')
    (directory/'untrusted').touch()
    wait((directory/'untrusted-sent').is_file, 'real client-originated token round trip')
    assert note['id'] in actives() and sibling['id'] not in actives()
    record('a token constructed by the unfocused client without launch authority cannot take focus')

    delayed, second = start(LATE)
    return_to_notes()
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
    trace = (run/'application-authority.jsonl').read_text()
    assert '"activation_token"' not in trace and '"activation-token"' not in trace
    record('the public worker diagnostic omits token values')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'launch-token-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'tests/clients/launch_token_probe.c', ROOT/'tests/clients/dbus_launcher_probe.py',
               *[ROOT/'scripts'/name for name in ('verify-session-profile.py', 'validation_dock.py',
                 'validation_remote.py', 'application_service.py', 'application_dbus.py', 'run-session.py')],
               *[ROOT/'crates/luma-compositor/src'/name for name in
                 ('xdg_activation.rs', 'launch_intents.rs', 'state.rs', 'focus.rs')]]
    hashes = {str(path.relative_to(ROOT)): sha(path) for path in sources}
    result = dict(passed=False, checks=[], source_sha256=hashes, remote=args.remote_input)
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
        with helpers.launch(run, home, None, remote=args.remote_input,
                            extra_env={'XDG_DATA_DIRS': str(base/'empty-system-data'),
                                       'PYTHONPATH': str(verify_runtime())}) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), binary, owners, record)
                except Exception:
                    state = control.state()['state']
                    result['failure'] = {key: state[key] for key in ('launch_intents', 'windows', 'applications')}
                    raise
                finally:
                    if remote:
                        remote.close(control)
        assert len(owners) == 3 and all(select.select([fd], [], [], 3)[0] for fd in owners.values())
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
