#!/usr/bin/env python3
"""Check the chosen XKB layout through the private host, clients and shortcuts."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import tempfile
import traceback

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput, _transport

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, remote, layout, variant, commands, result):
    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def metrics():
        return desk.control.request('metrics')

    def window(pid):
        return next((row for row in desk.state()['windows'] if row['pid'] == pid
                     and row['mapped'] and row['visible'] and row['buffer']), None)

    def host(*args):
        return subprocess.check_output(args, env=desk.env, text=True, timeout=5)

    def typed_key(name, keysym):
        if remote:
            remote.send(_transport.key(keysym, True) + _transport.key(keysym, False), 'layout-specific key')
        else:
            desk.send('key', name)

    actual = dict(re.findall(r'^(\w+):\s*(\S+)', host('setxkbmap', '-query'), re.M))
    assert actual['layout'] == layout and actual.get('variant', '') == variant, actual
    assert (desk.session['keyboard_layout'], desk.session['keyboard_variant'] or '') == (layout, variant)
    keymap = {int(code): symbol for code, symbol in re.findall(
        r'^keycode\s+(\d+)\s*=\s+(\S+)', host('xmodmap', '-pke'), re.M)}
    if variant == 'dvorak':
        assert (keymap[40], keymap[46]) == ('e', 'n'), keymap
    else:
        assert (keymap[29], keymap[52]) == ('z', 'y'), keymap
    result['host_mapping'] = {code:keymap[code] for code in (29, 40, 46, 49, 52)}
    record('the owned X display and running session use the requested XKB layout')

    notes = wait(lambda: window(desk.session['demo_pid']), 'real Notes')
    gtk = wait(lambda: window(desk.session['x11_pid']), 'real GTK XWayland')
    activate_window_menu(desk.control, desk.run, notes['id'], desk.send)
    desk.click(notes, dict(x=100, y=180, width=0, height=0))
    desk.send('key', 'z', 'y')
    expected = 'zy'
    if layout == 'de':
        typed_key('adiaeresis', 0xe4)
        expected += 'ä'
    wait(lambda: SESSION['read'](desk.run/'qt-ime.json')['text'] == expected, 'the Qt editor receives the layout text')
    result['notes_text'] = expected
    record('Qt Wayland receives the characters from the chosen layout')

    gx, gy, width, height = wait(lambda: SESSION['read'](desk.run/'x11-geometry.json').get('entry'), 'GTK input geometry')
    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    desk.click(gtk, dict(x=gx, y=gy, width=width, height=height))
    desk.send('key', 'y', 'z')
    gtk_text = 'yz'
    if layout == 'de':
        typed_key('udiaeresis', 0xfc)
        gtk_text += 'ü'
    wait(lambda: SESSION['read'](desk.run/'x11-state.json')['text'] == gtk_text, 'the XWayland editor receives the layout text')
    result['x11_text'] = gtk_text
    record('GTK XWayland uses the same layout as the Qt editor')

    desk.send('keydown', 'Super_L', 'key', 'Tab')
    try:
        preview = wait(lambda: s if (s := desk.state()['switcher'])['active'] else None, 'application preview opens with Tab')
        assert any(row['id'] == preview['selected'] and row['window'] == notes['id'] for row in preview['entries']), preview
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: window(notes['pid'])['active'], 'Super release activates Notes')
    desk.send('keydown', 'Super_L')
    try:
        physical = keymap[49]
        assert physical in ('grave', 'dead_circumflex'), physical
        if remote:
            typed_key(physical, {'grave':0x60, 'dead_circumflex':0xfe52}[physical])
        else:
            input_device = runpy.run_path(str(ROOT/'scripts/verify-remote-input.py'))['Input']
            with closing(input_device(desk.session['display'], desk.session['xauthority'], lambda *a, **k: None)) as keyboard:
                keyboard.raw_key(49, True)
                keyboard.raw_key(49, False)
        wait(lambda: (s := desk.state()['switcher'])['active'] and s['mode'] == 'windows', 'the key above Tab opens window cycling')
        desk.send('key', 'Escape')
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: not desk.state()['switcher']['active'], 'the same-app preview closes')
    assert window(notes['pid'])['active']
    record('the real switches retain their Tab and above-Tab keyboard positions')

    def desktop_shown():
        return desk.state()['workspaces']['desktop_shown']

    if variant == 'dvorak':
        desk.send('key', 'Super_L+e')
        wait(lambda: not metrics()['system_keys']['physical_keys'], 'the ordinary Super chord releases')
        assert not desktop_shown()
    desk.send('key', 'Super_L+d')
    wait(desktop_shown, 'Super+D uses the layout letter and reveals the desktop')
    desk.send('key', 'Super_L+d')
    wait(lambda: not desktop_shown() and window(notes['pid'])['active'], 'Super+D restores the original Notes')
    record('Show Desktop follows D even when that letter moves in the layout')

    if variant == 'dvorak':
        desk.send('key', 'Super_L+n')
        wait(lambda: not metrics()['system_keys']['physical_keys'], 'the ordinary Super chord releases')
        assert metrics()['session_lock'] == 'unlocked'
    desk.send('key', 'Super_L+l')
    wait(lambda: (commands/'locked').exists() and metrics()['session_lock'] == 'locked', 'Super+L reaches the real session locker')
    (commands/'draw').touch()
    wait(lambda: (commands/'painted').exists() and (commands/'keyboard').exists(), 'the locker draws and receives keyboard focus')
    desk.send('key', 'a', 'Return')
    wait(lambda: (commands/'unlocked').exists() and metrics()['session_lock'] == 'unlocked', 'the test locker unlocks')
    record('Lock follows L even when that letter moves in the layout')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--layout', choices=('de', 'dvorak'), required=True)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    layout, variant = ('us', 'dvorak') if args.layout == 'dvorak' else ('de', '')
    base = Path(tempfile.mkdtemp(prefix='keyboard-layout-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, commands = base/'home', base/'desktop', base/'locker-commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    paths = [Path(__file__).resolve(), ROOT/'scripts/run-session.py', ROOT/'remote/input_state.py',
             ROOT/'crates/luma-compositor/src/switcher_input.rs', ROOT/'crates/luma-compositor/src/state.rs']
    result = dict(passed=False, remote=args.remote_input, layout=layout, variant=variant, checks=[], sources={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})
    reference = (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))
    before = tuple(map(path_identity, reference))
    try:
        product, bundle, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key:bundle[key] for key in ('name', 'commit', 'profile')}
        fixture = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))['build_fixture']
        locker, _ = fixture(base)
        launcher = base/'locker'
        launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
        launcher.chmod(0o700)
        flags = ['--profile', 'release', '--with-x11', '--keyboard-layout', layout, '--session-locker', str(launcher)]
        if variant:
            flags.extend(('--keyboard-variant', variant))
        with launch(run, home, base/'profile', remote=args.remote_input, extra_args=flags) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), remote, layout, variant, commands, result)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and tuple(map(path_identity, reference)) == before
        result['checks'].append('the private desktop exits and the reference display stays intact')
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
