#!/usr/bin/env python3
"""Verify real XWayland startup notifications, application ownership and focus."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import sys
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from portal_runtime import verify as verify_runtime
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT/'tests/clients/x11_startup_probe.py'
APP = 'org.luma.X11Startup'
BUS = 'org.luma.X11StartupBus'
NAME = 'X11 "Startup"\\测试'
spec = importlib.util.spec_from_file_location('session_verification', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
fixture_spec = importlib.util.spec_from_file_location('x11_fixture', FIXTURE)
fixture = importlib.util.module_from_spec(fixture_spec)
fixture_spec.loader.exec_module(fixture)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def exercise(desk, x11, owners, record, groups):
    run = desk.run
    group_cases = [
        ('Output', 'group-output', 'an unmapped InputOutput leader supplies the startup ID'),
        ('Input', 'group-input', 'an unmapped InputOnly leader supplies the startup ID'),
        ('Updated', 'group-updated', 'a late group leader property reaches an already mapped member'),
        ('Override', 'group-override', 'a member startup ID overrides the matching leader ID'),
        ('Foreign', 'group-foreign', 'another X11 connection of the same process cannot supply the group ID'),
        ('Retired', 'group-retired', 'a reused leader XID cannot activate a member with its original hint'),
        ('Rebound', 'group-rebound', 'a fresh real WM_HINTS write can associate the new leader with its member'),
    ]
    entries = [(name, mode, True) for name, mode, _ in group_cases] if groups else [
        ('Exact', 'splash', True), ('Disabled', 'disabled', False), ('Failed', 'failed', True),
        ('Revoked', 'exact', True), ('Fallback', 'fallback', True), ('Idle', 'idle', True),
    ]
    for suffix, mode, notify in entries:
        desktop_id = APP+suffix+'.desktop'
        name = NAME if suffix == 'Exact' else desktop_id
        install_fixture_entry(run/'data', desktop_id, name.replace('\\', '\\\\'),
                              [sys.executable, FIXTURE, suffix, mode], visible=True)
        entry = run/'data/applications'/desktop_id
        with entry.open('a') as output:
            output.write('StartupNotify='+str(notify).lower()+'\n')
    (run/'data/applications'/(BUS+'.desktop')).write_text(
        f'[Desktop Entry]\nType=Application\nName={BUS}\nDBusActivatable=true\nStartupNotify=true\n')
    bus_output = run.parent/'bus.json'
    script = ROOT/'tests/clients/dbus_launcher_probe.py'
    python = ROOT/'.local/venv/bin/python'
    (run/'data/dbus-1/services'/(BUS+'.service')).write_text(
        f'[D-BUS Service]\nName={BUS}\nExec="{python}" "{script}" {BUS} "{bus_output}" startup\n')

    def shell():
        return helpers.read(run/'shell-state.json')

    def choose(desktop_id, *, expect_error=False):
        desk.open_launcher()
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', desktop_id)
        wait(lambda: [row['desktop_id'] for row in shell().get('filtered_catalog', [])] == [desktop_id], 'exact catalog entry')
        desk.send('key', 'Return')
        if not expect_error:
            wait(lambda: not shell().get('catalog_popup_visible'), 'Launcher closes after the launch')

    def new_entries(desktop_id):
        return [fields for kind, fields in x11.read() if kind == 'new:' and fields.get('APPLICATION_ID') == desktop_id]

    def removed(startup):
        return sum(kind == 'remove:' and fields.get('ID') == startup for kind, fields in x11.read())

    def launched(desktop_id):
        state = helpers.read(run/'application-service-state.json')
        return next((row for row in state.get('launches', []) if row['desktop_id'] == desktop_id), None)

    def start(suffix, notify=True):
        desktop_id = APP+suffix+'.desktop'
        choose(desktop_id)
        wire = wait(lambda: next(iter(new_entries(desktop_id)), None), 'real X11 startup sequence') if notify else None
        row = wait(lambda: launched(desktop_id), 'accepted application launch')
        app_dir = run/'applications'/row['instance']
        initial = wait(lambda: helpers.read(app_dir/'startup.json'), 'original process observation')
        assert initial['digest'] == (digest(wire['ID']) if wire else None)
        if suffix != 'Failed':
            owners[initial['pid']] = os.pidfd_open(initial['pid'])
        return app_dir, wire

    def window(title):
        return next((w for w in desk.state()['windows'] if w['title'] == title and w['visible']), None)

    def active(title):
        target = window(title)
        return target and target['active'] and target

    if groups:
        for name, mode, description in group_cases:
            directory, wire = start(name)
            known = wait(lambda: helpers.read(directory/'group.json'), 'original real window group')
            if mode in ('group-retired', 'group-rebound'):
                # The visible marker crosses the XWM queue after the original
                # group property. Only then let the client recycle the XID.
                marker = x11.create('Before group leader retirement')
                x11.map(marker)
                wait(lambda: window('Before group leader retirement'), 'real XWM lifecycle marker')
                x11.destroy(marker)
            (directory/'map').touch()
            sibling = wait(lambda: w if (w := window(name+' sibling')) and w['launch_instance_generation'] else None,
                           'original sibling is admitted')
            assert sibling['x11_id'] == known['sibling'] and not sibling['active']
            assert removed(wire['ID']) == 0
            (directory/'map-target').touch()
            target = wait(lambda: active(name+' target'), 'the selected group test window becomes active')
            if mode == 'group-updated':
                assert (directory/'mapped-before-publication').is_file()
            wait(lambda: removed(wire['ID']) == 1, 'only the exact launch completes')
            assert target['launch_instance_generation'] == sibling['launch_instance_generation']
            traces = re.sub(r'\x1b\[[0-9;]*m', '', (run/'compositor.log').read_text())
            assert re.search(r'X11 startup selected matching window\b[^\n]*\bxid='+str(target['x11_id'])+r'\b', traces), \
                'activation must use the matching property before ordinary fallback'
            assert not window(name+' leader')
            record(description, leader_xid=known['leader'], sibling_xid=known['sibling'], target_xid=target['x11_id'])
        return

    def select_notes():
        note = wait(lambda: window('Luma Notes'), 'original Notes window')
        before = desk.state()['launch_intents']['focus_choice_generation']
        desk.click(note, {'x': 560, 'y': 365, 'width': 10, 'height': 10})
        wait(lambda: active('Luma Notes') and desk.state()['launch_intents']['focus_choice_generation'] != before,
             'a real click chooses the original Notes window')

    directory, wire = start('Exact')
    startup = wire['ID']
    assert wire['NAME'] == NAME and wire['SCREEN'] == '0'
    assert removed(startup) == 0
    assert desk.state()['x11_startup_feedback']['count'] == 0
    record('one framed startup message carries the exact localized name and environment ID', id_sha256=digest(startup))

    foreign = x11.create('Unrelated connection')
    x11.set_startup(foreign, startup)
    x11.decorate(foreign)
    x11.map(foreign)
    unowned = wait(lambda: w if (w := window('Unrelated connection')) and w['x11_owner'] else None,
                   'different X11 client has its own proven owner')
    assert unowned['x11_owner']['pid'] == os.getpid() and not unowned['active']
    assert unowned['launch_instance_generation'] is None and removed(startup) == 0
    record('the startup property on another X11 client cannot match launch ownership or complete startup')
    x11.withdraw_decorated(foreign)
    wait(lambda: not window('Unrelated connection'), 'the decorated window withdraws')
    assert not x11.synthetic_configure(foreign), 'the WM reconfigured a withdrawn window'
    x11.destroy(foreign)

    (directory/'map').touch()
    splash = wait(lambda: w if (w := window('Exact splash')) and w['launch_instance_generation'] else None,
                  'an owned X11 splash bearing the exact startup ID')
    assert not splash['active'] and removed(startup) == 0
    record('retiring decoration hints on close preserves ownership of the next X11 window')
    (directory/'dismiss-splash').touch()
    wait(lambda: not window('Exact splash'), 'the splash withdraws before the document')
    record('a verified splash with the exact startup ID cannot consume document activation')
    sibling = wait(lambda: w if (w := window('Exact sibling')) and w['launch_instance_generation'] else None,
                   'first window is mapped and bound to the real application')
    assert not sibling['active'] and removed(startup) == 0
    (directory/'map-target').touch()
    target = wait(lambda: active('Exact target'), 'the original matching window takes foreground')
    wait(lambda: removed(startup) == 1, 'matching startup sequence completes')
    assert target['x11_owner'] and target['launch_instance_generation'] and not sibling['active']
    assert sibling['id'] < target['id']
    record('the verified startup target takes focus over an earlier sibling from the same process')

    def secondary(name, *, focused=False, fullscreen=False):
        (directory/name).touch()
        def admitted():
            candidate = window(name)
            return candidate and candidate['launch_instance_generation'] and candidate
        mapped = wait(admitted, 'secondary X11 role admitted: '+name)
        assert mapped['launch_instance_generation'] == target['launch_instance_generation']
        if fullscreen:
            assert not mapped['active'] and not mapped['fullscreen']
            (directory/(name+'-fullscreen')).touch()
            wait(lambda: (w := window(name)) and w['fullscreen'], 'fullscreen after first buffer')
        if focused:
            wait(lambda: active(name), 'foreground passed to '+name)
        else:
            assert active('Exact target') and not active(name), name
        (directory/(name+'-close')).touch()
        wait(lambda: not window(name) and active('Exact target'), 'editor retains keyboard focus')

    desk.send('key', 'o')
    secondary('Unrequested')
    desk.send('key', 'ctrl+o')
    secondary('Chooser', focused=True)
    secondary('Repeated')
    record('only one verified X11 chooser receives foreground after Ctrl+O')
    unrelated = x11.dialog('Unrelated modal', embedded=True)
    wait(lambda: (w := window('Unrelated modal')) and w['x11_owner'], 'unrelated X11 modal is mapped')
    assert active('Exact target') and not active('Unrelated modal')
    x11.destroy(unrelated)
    secondary('Modal', focused=True)
    record('a modal owned by an embedded widget requires the same verified launch instance')
    desk.send('key', 'F5', 'key', 'Escape')
    secondary('Cancelled', fullscreen=True)
    desk.send('key', 'F5')
    secondary('Presenter', focused=True, fullscreen=True)
    record('F5 follows late X11 fullscreen only if no other input intervened')

    choose(APP+'Exact.desktop')
    assert len(new_entries(APP+'Exact.desktop')) == 1
    record('launching an existing Exec instance creates no duplicate startup sequence')

    directory, wire = start('Disabled', notify=False)
    (directory/'map').touch()
    wait(lambda: active('Disabled sibling') or active('Disabled target'), 'plain X11 launch fallback')
    assert not new_entries(APP+'Disabled.desktop')
    record('StartupNotify=false preserves ordinary activation with no environment ID or root notification')

    directory, wire = start('Fallback')
    (directory/'map').touch()
    wait(lambda: active('Fallback sibling') and removed(wire['ID']) == 1,
         'ordinary focus fallback when the original client never sets _NET_STARTUP_ID')
    record('a notified application without a window property retains its verified focus fallback')

    _, wire = start('Failed')
    wait(lambda: removed(wire['ID']) == 1, 'failed process closes notification without a window', 7)
    assert not window('Failed target')
    record('a process exiting during startup completes its sequence without a mapped window')

    directory, wire = start('Revoked')
    select_notes()
    (directory/'map').touch()
    (directory/'map-target').touch()
    target = wait(lambda: window('Revoked target'), 'revoked launch still maps')
    wait(lambda: removed(wire['ID']) == 1, 'revoked launch still completes startup')
    assert not target['active'] and active('Luma Notes')
    record('a new user choice keeps focus when the verified X11 startup completes later')

    directory, wire = start('Idle')
    assert not removed(wire['ID'])
    wait(lambda: removed(wire['ID']) == 1, 'timeout completes an unresponsive startup', 17)
    process = helpers.read(directory/'startup.json')['pid']
    assert not select.select([owners[process]], [], [], 0)[0] and not window('Idle sibling')
    record('a notification expires for a live process that never maps a window')

    for count in (1, 2):
        choose(BUS+'.desktop')
        observation = wait(lambda: o if (o := helpers.read(bus_output)).get('calls') == count else None,
                           'D-Bus service receives activation')
        ids = wait(lambda: rows if len(rows := new_entries(BUS+'.desktop')) == count else None,
                   'one notification per D-Bus invocation')
        assert observation['startup_ids'] == [dict(method='Activate', digest=digest(row['ID'])) for row in ids]
        assert len({row['ID'] for row in ids}) == count and len(observation['tokens']) == count
        wait(lambda: removed(ids[-1]['ID']) == 1, 'D-Bus owner completes the startup wire sequence')
        if count == 1:
            owner = observation['pid']
            owners[owner] = os.pidfd_open(owner)
        else:
            assert observation['pid'] == owner
    record('D-Bus cold and repeated activation receive their own desktop-startup-id alongside Wayland tokens')

    select_notes()
    (run.parent/'reject-bus').touch()
    choose(BUS+'.desktop', expect_error=True)
    rejection = wait(lambda: o if (o := helpers.read(bus_output)).get('calls') == 3 else None,
                     'the existing D-Bus owner rejects the actual command')
    refused = new_entries(BUS+'.desktop')[2]['ID']
    assert rejection['startup_ids'][2]['digest'] == digest(refused)
    wait(lambda: removed(refused) == 1, 'failed warm D-Bus launch clears its own sequence', 7)
    wait(lambda: 'The probe refused activation' in (shell().get('launch_actions', {}).get('last', {}).get('reason') or ''),
         'the live Launcher reports the real D-Bus error')
    assert shell()['catalog_popup_visible']
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible') and active('Luma Notes'),
         'the original Notes window regains focus after dismissing the error')
    record('a rejected invocation on an existing D-Bus owner completes without taking focus')
    trace = (run/'application-authority.jsonl').read_text()
    assert '"x11_startup_id"' not in trace and '"activation_token"' not in trace
    record('application-authority diagnostics omit both activation values')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--window-groups', action='store_true')
    args = parser.parse_args()
    suite = 'x11-startup-groups' if args.window_groups else 'x11-startup'
    base = ROOT/'.local/verification'/f'{suite}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), FIXTURE, ROOT/'tests/clients/dbus_launcher_probe.py',
               *[ROOT/'scripts'/name for name in ('x11_test_client.py', 'desktop_catalog.py', 'application_content.py',
                   'application_service.py', 'application_dbus.py', 'run-session.py', 'verify-session-profile.py')],
               *[ROOT/'crates/luma-compositor/src'/name for name in
                   ('launch_intents.rs', 'launch_intents/x11_startup.rs', 'launch_intents/capacity.rs', 'main.rs')],
               ROOT/'crates/luma-compositor/src/window_owners.rs',
               *sorted((ROOT/'dependencies/smithay').glob('*.json')),
               *[ROOT/'dependencies/smithay'/name for name in ('0019-x11-startup-notification.patch',
                                                               '0020-x11-startup-group-leader.patch')]]
    source_hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    result = dict(passed=False, suite=suite, remote_input=args.remote_input, checks=[], source_sha256=source_hashes)
    owners = {}
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in paths]

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, None, remote=args.remote_input, extra_args=('--with-x11',),
                            extra_env={'XDG_DATA_DIRS': str(base/'empty-system-data'),
                                       'PYTHONPATH': str(verify_runtime()),
                                       'DESKTOP_STARTUP_ID': 'inherited-id-must-not-reach-apps'}) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                x11 = fixture.StartupWindows(session['xwayland_display'], session['xwayland_authority'])
                try:
                    x11.observe()
                    exercise(helpers.Desktop(run, session, control, remote), x11, owners, record, args.window_groups)
                except Exception:
                    state = control.state()['state']
                    result['failure'] = {key: state[key] for key in ('launch_intents', 'windows')}
                    raise
                finally:
                    x11.close()
                    if remote:
                        remote.close(control)
        assert len(owners) == (7 if args.window_groups else 6)
        assert all(select.select([fd], [], [], 3)[0] for fd in owners.values())
        assert [path_identity(path) for path in paths] == reference
        assert all(hashlib.sha256((ROOT/path).read_bytes()).hexdigest() == expected for path, expected in source_hashes.items())
        record('original clients terminate with the private XWayland session and the reference display stays intact')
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
