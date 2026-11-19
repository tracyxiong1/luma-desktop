#!/usr/bin/env python3
"""Exercise the real Launcher against cold and already-running D-Bus apps."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import select
import subprocess
import time

from control_client import ControlClient
from portal_runtime import verify as verify_runtime
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
COLD = 'org.luma.Cold-Application'
WARM = 'org.luma.WarmApplication'
DELAYED = 'org.luma.DelayedApplication'
spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise(desk, base, record, owners):
    run = desk.run
    applications = run/'data/applications'
    services = run/'data/dbus-1/services'
    sentinel = base/'exec-used'
    for name in (COLD, WARM, DELAYED):
        fallback = f'Exec=/usr/bin/touch {sentinel}\n' if name == COLD else ''
        (applications/(name+'.desktop')).write_text('[Desktop Entry]\nType=Application\n'
                                                     f'Name={name}\nDBusActivatable=true\n'+fallback)

    def install(name, mode):
        python = ROOT/'.local/venv/bin/python'
        probe = ROOT/'tests/clients/dbus_launcher_probe.py'
        program = f'"{python}" "{probe}" {name} "{base/(name+".json")}" {mode}'
        (services/(name+'.service')).write_text(f'[D-BUS Service]\nName={name}\nExec={program}\n')

    def shell():
        return helpers.read(run/'shell-state.json')

    def launch(name):
        value = helpers.read(run/'application-service-state.json')
        return next((row for row in reversed(value.get('launches', [])) if row['desktop_id'] == name+'.desktop'), None)

    def query(name):
        desk.send('key', 'Super_L+F6')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted Dock navigation')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'actual Launcher focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', name)
        wait(lambda: [row['desktop_id'] for row in shell().get('filtered_catalog', [])] == [name+'.desktop'],
             'exact application result')

    def proved_window(name):
        snapshot = desk.state()
        slot = launch(name)
        if not slot or slot['state'] != 'running':
            return None
        app = next((app for app in snapshot['applications'] if app['desktop_id'] == name+'.desktop'
                    and app['instance'] == slot['instance'] and app['identity_source'] == 'session_launch'), None)
        return next((w for w in snapshot['windows'] if app and w['application'] == app['id'] and w['mapped']
                     and w['active'] and w['pid'] == slot['pid']), None)

    def observation(name, calls):
        result = helpers.read(base/(name+'.json'))
        return result if result.get('calls') == calls else None

    def accepted(name, calls):
        record_value = wait(lambda: observation(name, calls), 'the original service received Activate')
        if record_value['pid'] not in owners:
            owners[record_value['pid']] = os.pidfd_open(record_value['pid'])
        window = wait(lambda: proved_window(name), 'the authorized launch binds and focuses the exact original window')
        assert window['pid'] == record_value['pid']
        wait(lambda: not shell().get('catalog_popup_visible'), 'successful activation closes its Launcher')
        return window

    wait(lambda: shell().get('application_service_ready'), 'application directory')
    query(COLD)
    desk.send('key', 'Return')
    wait(lambda: (row := launch(COLD)) and row['state'] == 'failed' and 'D-Bus' in row['detail'], 'actual service lookup fails')
    wait(lambda: shell().get('launch_actions', {}).get('committing') == 0, 'Launcher receives the rejected method result')
    assert not sentinel.exists() and shell()['catalog_popup_visible']
    assert shell()['switcher_ui']['catalog_popup_native_focused']
    record('missing D-Bus service returns an actionable failure without running Exec or losing the search')

    install(COLD, 'cold')
    desk.send('key', 'Return')
    first = accepted(COLD, 1)
    desk.send('type', '--clearmodifiers', '--', 'real-dbus-terminal-input')
    wait(lambda: helpers.read(base/(COLD+'.json')).get('text') == 'real-dbus-terminal-input', 'real focus reaches the bus-launched application')
    record('same-query retry cold-starts the D-Bus service, binds its native window and receives real input')

    query(COLD)
    desk.send('key', 'Return')
    same = accepted(COLD, 2)
    assert (same['id'], same['pid']) == (first['id'], first['pid']) and not sentinel.exists()
    record('choosing a running bus application calls Activate on its original owner and keeps the same window')

    install(WARM, 'warm')
    address = desk.session['dbus_address']
    subprocess.run(['busctl', '--address='+address, '--timeout=3', 'call', 'org.freedesktop.DBus',
                    '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'StartServiceByName', 'su', WARM, '0'],
                   check=True, capture_output=True, timeout=5)
    preexisting = wait(lambda: desk.window(WARM), 'an already-running bus service maps before Launcher authorization')
    sibling = wait(lambda: desk.window('org.luma.UnrelatedBusWindow'), 'same process exposes a different desktop window')
    assert preexisting['pid'] == sibling['pid'] and preexisting['client_generation'] == sibling['client_generation']
    assert observation(WARM, 0) and launch(WARM) is None
    query(WARM)
    desk.send('key', 'Return')
    window = accepted(WARM, 1)
    assert (window['id'], window['pid']) == (preexisting['id'], preexisting['pid'])
    unrelated = desk.window('org.luma.UnrelatedBusWindow')
    assert unrelated and unrelated['id'] == sibling['id'] and unrelated['application'] != window['application']
    record('an already-connected service without an Exec field binds only its original matching Wayland window')

    install(DELAYED, 'slow')
    query(DELAYED)
    desk.send('key', 'Return')
    delayed = wait(lambda: observation(DELAYED, 1), 'the accepted call entered the delayed application method')
    owners[delayed['pid']] = os.pidfd_open(delayed['pid'])
    assert shell()['launch_actions']['committing'] == 1
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible') and shell()['switcher_ui']['root_focused'],
         'Escape dismisses the actual pending Launcher and returns to the Dock')
    desk.send('key', 'Escape')
    wait(lambda: any(w['id'] == window['id'] and w['active'] for w in desk.state()['windows']),
         'the second Escape returns focus to the original application')
    background = wait(lambda: desk.window(DELAYED), 'the already-authorized delayed application eventually maps')
    wait(lambda: (row := launch(DELAYED)) and row['state'] == 'running', 'late window binds the accepted desktop ID')
    state = desk.state()
    assert not any(w['id'] == background['id'] and w['active'] for w in state['windows'])
    assert any(w['id'] == window['id'] and w['active'] for w in state['windows'])
    record('Escape revokes foreground while the accepted D-Bus method and its background window complete')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'dbus-launcher-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    references = [path_identity(p) for p in paths]
    owners = {}
    sources = [Path(__file__), ROOT/'tests/clients/dbus_launcher_probe.py',
               *[ROOT/'scripts'/name for name in ('application_dbus.py', 'application_service.py', 'application_content.py',
                 'desktop_catalog.py', 'application_model.py', 'run-session.py', 'run-session.sh',
                 'verify-session-profile.py', 'validation_remote.py')],
               ROOT/'shell/Shell.qml', ROOT/'shell/main.py', ROOT/'shell/launch_actions.py',
               ROOT/'crates/luma-compositor/src/launch_intents.rs', ROOT/'crates/luma-compositor/src/launch_intents/capacity.rs',
               ROOT/'crates/luma-compositor/src/shell_actions.rs', ROOT/'crates/luma-compositor/src/shell_input/popup.rs',
               ROOT/'crates/luma-compositor/src/dock_keyboard.rs',
               ROOT/'crates/luma-compositor/src/workspaces.rs']
    hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    result = dict(passed=False, checks=[], source_sha256=hashes, remote=args.remote_input)

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        env = {'PYTHONPATH': str(verify_runtime()), 'XDG_DATA_DIRS': str(base/'empty-system-data')}
        with helpers.launch(run, home, None, remote=args.remote_input, extra_env=env) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), base, record, owners)
                except Exception:
                    state = control.state()['state']
                    result['failure'] = {key: state[key] for key in ('launch_intents', 'windows', 'applications')}
                    raise
                finally:
                    if remote:
                        remote.close(control)
        assert len(owners) == 3 and all(select.select([fd], [], [], 3)[0] for fd in owners.values())
        assert [path_identity(p) for p in paths] == references
        record('all real activated owners stop with the isolated session and the reference display stays intact')
        assert all(hashlib.sha256((ROOT/path).read_bytes()).hexdigest() == sha for path, sha in hashes.items())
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
