#!/usr/bin/env python3
"""Observe startup notifications from a separate X11 launcher in the actual Shell."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import time

from capture import capture
from control_client import ControlClient
from validation import DesktopTarget, path_identity, source_digests, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helpers = load('session_validation', 'scripts/verify-session-profile.py')
fixture = load('x11_startup_fixture', 'tests/clients/x11_startup_probe.py')


def exercise(desk, x11, record, product):
    run = desk.run

    def quote(value):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def send(kind, identity, **fields):
        pairs = dict(ID=identity, **fields)
        text = kind + ': ' + ' '.join(key+'='+quote(value) for key, value in pairs.items())
        x11.broadcast((text+'\0').encode())

    def core():
        return desk.state()['x11_startup_feedback']

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {}).get('startup_feedback', {})

    def feedback(count, name='', timeout=15):
        expected = '' if count == 0 else f'Starting {name}…' if count == 1 else f'Starting {count} apps…'
        wait(lambda: core() == dict(count=count, name=name), f'Core tracks {count} startup notifications', timeout)
        wait(lambda: panel().get('visible') == (count > 0) and panel().get('text') == expected,
             'the real menu bar presents the current notification')

    def window(title):
        return next((row for row in desk.state()['windows'] if row['title'] == title and row['visible']), None)

    def admitted(title):
        return wait(lambda: row if (row := window(title)) and row['x11_owner'] else None, title+' is admitted')

    notes = wait(lambda: window('Luma Notes'), 'original Notes window')
    desk.click(notes, {'x': 520, 'y': 180, 'width': 10, 'height': 10})
    wait(lambda: window('Luma Notes')['active'], 'real pointer focuses Notes')
    choice = desk.state()['launch_intents']['focus_choice_generation']
    accepted = desk.state()['launch_intents']['total_accepted']

    first = 'external-first_TIME1'
    amended = '<b>编辑</b> "A" \\ B'
    send('change', first, NAME=amended)
    send('new', first, NAME='Old label', SCREEN='0')
    feedback(1, amended)
    assert window('Luma Notes')['active']
    record('a change before new applies the literal UTF-8 name in the existing menu bar')

    second = 'external-second_TIME2'
    sender = x11.input_only()
    payload = b'new: ID=external-second_TIME2 NAME="Other app" SCREEN=0\0'
    x11.emit(sender, payload[:20], begin=True)
    send('change', first, SILENT='1')
    feedback(0)
    for index in range(20, len(payload), 20):
        x11.emit(sender, payload[index:index+20], begin=False)
    x11.destroy(sender)
    feedback(1, 'Other app')
    send('change', first, SILENT='0')
    feedback(2, 'Other app')
    record('interleaved fragments and SILENT updates independently track two startup sequences')

    send('remove', second)
    send('new', second, NAME='Replay', SCREEN='0')
    send('change', first, NAME='Still starting')
    feedback(1, 'Still starting')
    send('remove', first)
    feedback(0)
    record('completion removes feedback and a replay of the same startup ID remains retired')

    x11.broadcast(b'new: ID=bad-screen NAME="Wrong screen" SCREEN=1\0')
    x11.broadcast(b'new: ID=bad-utf NAME="\xff" SCREEN=0\0')
    x11.broadcast(b'new: ID=bad-quote NAME="never closed SCREEN=0\0')
    x11.broadcast(b'new: ID=oversize NAME="'+b'a'*4096+b'" SCREEN=0\0')
    sender = x11.input_only()
    x11.emit(sender, b'new: ID=orphan ', begin=False)
    x11.emit(sender, b'NAME=Foo SCREEN=0\0', begin=False)
    x11.emit(sender, b'new: ID=bad-format ', begin=True, format=32)
    x11.emit(sender, b'NAME=Foo SCREEN=0\0', begin=False)
    # Reusing a sender with a fresh BEGIN discards its incomplete previous message.
    x11.emit(sender, b'new: ID=fragment-ab', begin=True)
    payload = b'new: ID=valid-marker NAME="Valid after invalid frames" SCREEN=0\0'
    for index in range(0, len(payload), 20):
        x11.emit(sender, payload[index:index+20], begin=index == 0)
    x11.destroy(sender)
    feedback(1, 'Valid after invalid frames')
    send('remove', 'valid-marker')
    feedback(0)
    record('wrong screens, malformed text, excess bytes and orphan fragments leave no feedback')

    send('new', 'matched_TIME3', NAME='Opening helper', SCREEN='0')
    feedback(1, 'Opening helper')
    leader = x11.input_only()
    x11.set_startup(leader, 'matched_TIME3')
    member = x11.create('External group member')
    x11.set_group(member, leader)
    x11.map(member)
    target = admitted('External group member')
    feedback(0)
    assert target['launch_instance_generation'] is None and not target['active']
    assert window('Luma Notes')['active'] and desk.state()['launch_intents']['total_accepted'] == accepted
    x11.destroy(member)
    x11.destroy(leader)
    record('an admitted group member completes feedback without authorizing focus or an application launch')

    x11.observe()
    old = x11.create('Existing class window')
    x11.set_class(old, 'legacy', 'LegacyClass')
    x11.map(old)
    admitted('Existing class window')
    legacy = 'legacy-"first"_TIME4'
    fresh = 'legacy-second_TIME5'
    send('new', legacy, NAME='First legacy window', SCREEN='0', WMCLASS='LegacyClass')
    feedback(1, 'First legacy window')
    send('new', fresh, NAME='Second legacy window', SCREEN='0', WMCLASS='legacy')
    feedback(2, 'Second legacy window')
    new = x11.create('New class window')
    x11.set_class(new, 'legacy', 'LegacyClass')
    x11.map(new)
    admitted('New class window')
    feedback(1, 'Second legacy window')
    last = x11.create('Second class window')
    x11.set_class(last, 'legacy', 'DifferentClass')
    x11.map(last)
    admitted('Second class window')
    feedback(0)
    removals = [fields['ID'] for kind, fields in x11.read() if kind == 'remove:']
    assert removals == [legacy, fresh]
    record('WMCLASS uses one new verified window per sequence and broadcasts matching completion')

    # A late exact ID on the same live window still outranks class matching.
    exact = 'legacy-exact_TIME8'
    send('new', exact, NAME='Explicit startup', SCREEN='0', WMCLASS='LegacyClass')
    feedback(1, 'Explicit startup')
    x11.set_startup(new, exact)
    feedback(0)
    assert [fields['ID'] for kind, fields in x11.read() if kind == 'remove:'] == [legacy, fresh, exact]
    assert window('Luma Notes')['active'] and desk.state()['launch_intents']['total_accepted'] == accepted
    for xid in (last, new, old):
        x11.destroy(xid)
    record('an explicit startup ID completes feedback on a previously matched window without stealing focus')

    send('new', 'restart_TIME6', NAME='Waiting across restart', SCREEN='0')
    feedback(1, 'Waiting across restart')
    previous = helpers.read(run/'session.json')['shell_pid']
    assert helpers.command(run, 'restart-shell', session_root=product).returncode == 0
    wait(lambda: (session := helpers.read(run/'session.json')).get('shell_status') == 'running'
         and session['shell_pid'] != previous and helpers.read(run/'shell-state.json').get('application_service_ready'),
         'replacement Shell is ready')
    feedback(1, 'Waiting across restart')
    feedback(0, timeout=17)
    assert window('Luma Notes')['active'] and desk.state()['launch_intents']['focus_choice_generation'] == choice
    desk.send('key', 'x')
    input_text = run/'input.txt'
    wait(lambda: input_text.is_file() and input_text.read_text().endswith('x'), 'original Notes accepts real typing')
    record('the same status is restored by a replacement Shell, expires, and preserves real Notes input')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.25)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
    wait(lambda: helpers.read(run/'shell-state.json').get('top_panel', {}).get('width') == 640,
         'the actual menu bar adapts to a compact output')
    long_name = 'Very long application name '+('for compact displays ' * 2)
    send('new', 'compact_TIME7', NAME=long_name, SCREEN='0')
    feedback(1, long_name)
    def compact():
        rendered = helpers.read(run/'shell-state.json').get('top_panel', {})
        status = rendered.get('startup_feedback', {})
        clock = rendered.get('clock_geometry', {})
        return status.get('truncated') and status['x'] + status['width'] <= clock['x']
    wait(compact, 'the startup label elides without covering the clock')
    def hint():
        return helpers.read(run/'shell-state.json')['top_panel']['header_hint']
    status = panel()
    scale = desk.state()['outputs'][0]['scale']
    def shot():
        return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
    before = shot()
    desk.send('mousemove', round((status['x'] + status['width']/2)*scale), round(14*scale))
    shown = wait(lambda: h if (h := hint()).get('text') == status['text']
                 and h['lines'] > 1 and not h['truncated'] else None, 'full startup name wraps beneath the panel', 5)
    assert not shown['focused'] and window('Luma Notes')['active'], shown
    assert 0 <= shown['x'] and shown['x'] + shown['width'] <= 640 and shown['y'] >= 28, shown
    from PIL import ImageChops
    left, top = shown['x'], shown['y']
    def painted():
        frame = shot()
        diff = ImageChops.difference(before, frame).convert('L')
        for y in (top+15, top+shown['height']-15):
            region = diff.crop(tuple(round(v*scale) for v in (left+15, y-5, left+shown['width']-15, y+5)))
            if sum(region.histogram()[60:]) < 50:
                return None
        return frame
    wait(painted, 'both lines of startup feedback appear in the frame', 4).save(run/'startup-hint.png')
    send('remove', 'compact_TIME7')
    feedback(0)
    wait(lambda: not hint(), 'startup hint retires without moving the pointer')
    assert window('Luma Notes')['active']
    record('a truncated startup label reveals its full name without taking focus and retires on completion')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not __debug__:
        parser.error('Assertions required')
    target = DesktopTarget(vars(helpers), args.installed_bundle)
    base = ROOT/'.local/verification'/f'external-x11-startup-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    def sources():
        return source_digests(ROOT, target.root,
            drivers=['tests/clients/x11_startup_probe.py', 'scripts/verify-external-x11-startup.py',
                     'scripts/verify-session-profile.py', 'scripts/validation_remote.py', 'scripts/validation.py',
                     'scripts/x11_test_client.py'],
            runtime=['shell/TopPanel.qml', 'shell/main.py', 'scripts/sessionctl.py',
                     *['crates/luma-compositor/src/'+name for name in ('x11_startup_notifications.rs', 'xwayland.rs',
                       'control.rs', 'state.rs', 'main.rs', 'launch_intents/x11_startup.rs', 'window_state/store.rs')],
                     'dependencies/smithay/source.json', 'dependencies/smithay/0021-x11-startup-notification-receive.patch'])

    hashes = sources()
    result = dict(passed=False, remote_input=args.remote_input, checks=[], source_sha256=hashes)
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in paths]

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with target.launch(run, home, None, remote=args.remote_input, extra_args=('--with-x11',),
                           extra_env={'XDG_DATA_DIRS': str(base/'empty-system-data')}) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            xnumber = session['xwayland_display'][1:]
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                x11 = fixture.StartupWindows(session['xwayland_display'], session['xwayland_authority'])
                try:
                    exercise(helpers.Desktop(run, session, control, remote), x11, record, target.root)
                except Exception:
                    model = control.state()['state']
                    result['failure'] = {key: model[key] for key in ('windows', 'launch_intents', 'x11_startup_feedback')}
                    raise
                finally:
                    x11.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in paths] == reference
        assert not Path('/tmp/.X11-unix/X'+xnumber).exists()
        assert sources() == hashes
        record('the private X11 display is cleaned up and the reference desktop remains intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        try:
            target.check_seal(result)
        except Exception:
            result['passed'] = False
            raise
        finally:
            (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
            print(base, flush=True)


if __name__ == '__main__':
    main()
