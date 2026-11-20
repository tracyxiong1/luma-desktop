#!/usr/bin/env python3
"""Exercise the protected Wayland locker with real compositor and input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REMOTE_STRIP = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
CLIENT = ROOT/'tests/clients/session-lock.c'
CORE = ROOT/'target/debug/luma-compositor'
BLACK = (0, 0, 0)
LOCK_COLOR = (34, 75, 92)


def build_fixture(base):
    crate = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13'))
    protocol = crate/'protocols/staging/ext-session-lock/ext-session-lock-v1.xml'
    sysroot = ROOT/'.local/sysroot/usr'
    scanner = sysroot/'bin/wayland-scanner'
    source = base/'ext-session-lock-v1.c'
    header = base/'ext-session-lock-v1-client.h'
    for mode, path in [('client-header', header), ('private-code', source)]:
        subprocess.run([scanner, mode, protocol, path], check=True)
    binary = base/'lock-fixture'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I'+str(sysroot/'include'), '-I'+str(base), CLIENT, source,
                    '-L'+str(sysroot/'lib/x86_64-linux-gnu'), '-lwayland-client', '-o', binary], check=True)
    return binary, protocol


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exercise(base, binary, *, remote_input, dual, record, premature=False):
    home, run, commands = base/'home', base/'live', base/'commands'
    home.mkdir(0o700, parents=True)
    commands.mkdir(0o700)
    if premature:
        (commands/'premature').touch()
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    locker.chmod(0o700)
    extra = ['--session-locker', str(locker)]
    if dual:
        extra += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']

    with HELPERS['launch'](run, home, None, remote=remote_input, extra_args=extra) as (_, session):
        assert session['display'] != ':1'
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            try:
                desktop = HELPERS['Desktop'](run, session, control, remote)
                verify_lock(desktop, run, commands, binary, dual, record, premature)
            finally:
                if remote:
                    remote.close(control)


def verify_lock(desktop, run, commands, binary, dual, record, premature):
    session, control, remote = desktop.session, desktop.control, desktop.remote
    app_env = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
                   WAYLAND_DISPLAY=session['wayland_display'])
    app_env.pop('WAYLAND_SOCKET', None)
    subprocess.run([binary, '--probe'], env=app_env, check=True, timeout=5)
    record('the normal Wayland socket does not advertise the lock manager')

    notes = 'org.luma.Probe'
    window = wait(lambda: desktop.window(notes), 'Notes mapped')
    assert len(desktop.state()['outputs']) == (2 if dual else 1)
    notes_text = run/'input.txt'
    notes_spot = (window['x']+100, window['y']+180)

    def text():
        return notes_text.read_text() if notes_text.exists() else ''

    def metric():
        return control.request('metrics')

    def frame(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    def solid(name, rgb):
        target = tuple((component, component) for component in rgb)
        wait(lambda: frame(name).getextrema() == target, name)
        if remote:
            wait(lambda: REMOTE_STRIP(remote, 80, 384, 96, y=120).getextrema() == target, name+' over RFB')

    def mark(name):
        path = commands/name
        return wait(lambda: path.is_file() and path.read_text().strip(), name)

    def lock():
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        mark('locked')
        wait(lambda: metric()['session_lock'] == 'locked', 'confirmed lock state')
        assert metric()['presented_windows'] == []

    desktop.send('mousemove', *notes_spot, 'click', 1, 'type', '--clearmodifiers', '--', 'before')
    wait(lambda: text() == 'before', 'real Notes input')
    assert frame('00-desktop').getextrema() != ((0, 0),)*3
    if premature:
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        mark('protocol-error')
        wait(lambda: metric()['session_lock'] == 'locker_unavailable', 'premature locker rejected')
        solid('premature-unlock-rejected', BLACK)
        assert metric()['presented_windows'] == [] and text() == 'before'
        record('a premature protocol unlock is rejected and cannot expose the desktop')
        return
    lock()
    solid('01-black-at-confirmation', BLACK)
    record('the confirmed lock frame replaces the entire desktop before the locker paints')

    desktop.send('mousemove', *notes_spot, 'click', 1, 'key', 'b')
    (commands/'draw').touch()
    mark('painted')
    solid('02-locker', LOCK_COLOR)
    desktop.send('key', 'z', 'Return')
    mark('keyboard')
    mark('rejected')
    assert metric()['session_lock'] == 'locked' and metric()['presented_windows'] == []
    assert text() == 'before'
    record('only the locker receives keyboard input and a rejected credential leaves the session locked')

    (commands/'retire').touch()
    mark('retired')
    solid('03-role-destroyed', BLACK)
    (commands/'retire').unlink()
    (commands/'replace').touch()
    mark('replaced')
    solid('04-role-replaced', LOCK_COLOR)
    record('destroying just the lock role blanks the output until a replacement commits')

    desktop.send('key', 'a', 'Return')
    mark('unlocked')
    wait(lambda: metric()['session_lock'] == 'unlocked' and metric()['presented_windows'],
         'desktop presents after approved unlock')
    desktop.send('key', 'c')
    wait(lambda: text() == 'beforec', 'restored keyboard focus')
    record('the confirmed locker can unlock and the previously focused Notes receives new input')

    for entry in commands.iterdir():
        entry.unlink()
    lock()
    (commands/'draw').touch()
    solid('05-second-lock', LOCK_COLOR)
    pid = int(mark('pid'))
    info = Path(f'/proc/{pid}/status').read_text()
    assert f'PPid:\t{session["compositor_pid"]}\n' in info
    os.kill(pid, signal.SIGKILL)
    wait(lambda: metric()['session_lock'] == 'locker_unavailable', 'reaped locker')
    desktop.send('mousemove', *notes_spot, 'click', 1, 'key', 'a', 'Return', 'd')
    solid('06-locker-killed', BLACK)
    time.sleep(.2)
    assert text() == 'beforec' and metric()['presented_windows'] == []
    record('a killed locker leaves black frames and subsequent input cannot reach the desktop')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='session-lock-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    files = [Path(__file__).resolve(), CLIENT, ROOT/'dependencies/smithay/0026-session-lock-lifecycle.patch',
             ROOT/'dependencies/smithay/source.json', ROOT/'scripts/run-session.py']
    files.extend(ROOT/'crates/luma-compositor/src'/name for name in (
        'control.rs', 'focus.rs', 'handlers/mod.rs', 'handlers/xdg_shell.rs', 'ime_gate.rs', 'input.rs', 'main.rs',
        'remote_seat.rs', 'session_lock.rs', 'state.rs', 'switcher_input.rs', 'window_layout.rs',
        'winit.rs', 'winit/render.rs', 'xwayland.rs',
    ))
    result = dict(passed=False, remote_input=args.remote_input, dual_output=args.dual_output,
                  compositor_sha256=digest(CORE), checks=[],
                  source_sha256={str(path.relative_to(ROOT)): digest(path) for path in files})
    reference = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')))
    original = tuple(map(path_identity, reference))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, protocol = build_fixture(base)
        result['fixture_sha256'] = digest(binary)
        result['protocol_sha256'] = digest(protocol)
        exercise(base, binary, remote_input=args.remote_input, dual=args.dual_output, record=record)
        if not (args.remote_input or args.dual_output):
            exercise(base/'premature', binary, remote_input=False, dual=False, record=record, premature=True)
        assert original == tuple(map(path_identity, reference))
        record('the reference display socket and lock retained their identity')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
