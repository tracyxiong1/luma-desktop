#!/usr/bin/env python3
"""Verify held remote input when a native Wayland Firefox loses browser focus."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from display_lease import DisplayLease, cleanup_xserver_paths, snapshot_xserver_paths, wait_xserver
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
HOST = runpy.run_path(str(ROOT/'scripts/verify-pointer-gestures.py'))
TARGET = 'org.luma.FirefoxFocusTarget'
KEYBOARD_LEAVE = re.compile(r'wl_keyboard[#@]\d+\.leave\([^\n]+')


def exercise(send, target, run, control, trace, record, expect_blur):
    def owner():
        state = control.request('remote_input_status')['remote_input']
        assert state['phase'] == 'active', state['phase']
        return state['source_epoch'], state['browser_lease']

    def text():
        return SESSION['read'](run/'qt-ime.json').get('text')

    def active_window():
        return next((w for w in control.state()['state']['windows'] if w['active']), None)

    def input_state():
        metrics = control.request('metrics')
        return (metrics['keyboard_pressed_count'], metrics['system_keys']['physical_keys'],
                control.state()['state']['switcher']['active'])

    def trace_since(offset):
        with trace.open('rb') as stream:
            stream.seek(offset)
            return stream.read().decode(errors='replace')

    def focus_editor():
        send('mousemove', 420, 400, 'click', 1)
        time.sleep(.15)
        return SESSION['read'](run/'qt-ime.json').get('focused')

    wait(focus_editor, 'the viewer has real input focus in the original Notes')
    send('key', 'x')
    wait(lambda: text() == 'x', 'real Wayland Firefox types into the original Notes')
    notes = active_window()
    assert notes['app_id'] == 'org.luma.Probe' and input_state() == (0, 0, False)
    lease = owner()
    assert not target.state()['keyboard_focus']

    def open_switcher():
        send('keydown', 'Super_L', 'key', 'Tab')
        wait(lambda: input_state() == (0, 1, True), 'remote switcher opens with Super held')
        assert active_window()['id'] == notes['id']

    def lose_focus(key, held_state):
        wait(lambda: input_state() == held_state, 'original input is held remotely')
        mark = trace.stat().st_size
        started = time.monotonic()
        send('mousemove', 1440, 820, 'click', 1)
        target.wait(lambda state: state.get('keyboard_focus'), 'other Wayland client has keyboard focus')
        leave = wait(lambda: KEYBOARD_LEAVE.search(trace_since(mark)), 'Firefox receives wl_keyboard.leave')
        record('the reference compositor transfers keyboard focus to the other Wayland client',
               key=key, wayland_event=leave[0])
        if expect_blur == 'delivered':
            wait(lambda: input_state() == (0, 0, False), 'remote input clears while Firefox is unfocused', 2)
            elapsed_ms = (time.monotonic()-started)*1000
            send('keyup', key)
            assert input_state() == (0, 0, False)
        else:
            send('keyup', key)
            time.sleep(2)
            elapsed_ms = (time.monotonic()-started)*1000
            assert input_state() == held_state
        assert target.state()['keyboard_focus'] and active_window()['id'] == notes['id'] and owner() == lease
        pressed, physical, switcher = input_state()
        return dict(key=key, elapsed_ms=round(elapsed_ms, 2), pressed=pressed,
                    physical_keys=physical, switcher=switcher)

    open_switcher()
    record('observed the held switcher after native keyboard focus leaves Firefox', **lose_focus('Super_L', (0, 1, True)))
    send('mousemove', 420, 400, 'click', 1, 'key', 'z')
    wait(lambda: text() == 'xz', 'the first new key reaches the original remote editor once')
    assert not target.state()['keyboard_focus'] and owner() == lease and input_state() == (0, 0, False)
    record('returning to the original viewer types once without changing the desktop or lease')

    send('keydown', 'Control_L')
    record('observed the ordinary modifier after native keyboard focus leaves Firefox', **lose_focus('Control_L', (1, 1, False)))
    send('mousemove', 420, 400, 'click', 1, 'key', 'z')
    wait(lambda: not target.state()['keyboard_focus'], 'Firefox regains Wayland keyboard focus')
    wait(lambda: text() == 'xzz' and input_state() == (0, 0, False), 'ordinary input resumes without Ctrl')
    record('the first input on returning also clears the ordinary modifier')
    open_switcher()
    time.sleep(2)
    assert input_state() == (0, 1, True)
    switcher = control.state()['state']['switcher']
    selected = next(entry['window'] for entry in switcher['entries'] if entry['id'] == switcher['selected'])
    send('keyup', 'Super_L')
    wait(lambda: input_state() == (0, 0, False) and active_window()['id'] == selected,
         'an actual foreground release activates the selected window')
    assert owner() == lease and text() == 'xzz'
    record('a foreground two-second hold persists and the real release confirms its selection')


def reference_browser(stack, runtime, reference, binary, output, url):
    libraries = reference/'usr/lib/x86_64-linux-gnu'
    sway = reference/'usr/bin/sway'
    home = runtime/'home'
    home.mkdir(mode=0o700)
    lease = stack.enter_context(DisplayLease(100, 200))
    display = f':{lease.number}'
    auth = runtime/'xauthority'
    subprocess.run(['xauth', '-f', auth, 'add', display, '.', secrets.token_hex(16)],
                   check=True, capture_output=True)
    host_env = {name: value for name, value in os.environ.items() if not name.startswith('LUMA_') and
                name not in ('WAYLAND_DISPLAY', 'WAYLAND_SOCKET', 'DBUS_SESSION_BUS_ADDRESS', 'SESSION_MANAGER')}
    host_env.update(DISPLAY=display, XAUTHORITY=str(auth), HOME=str(home), XDG_RUNTIME_DIR=str(runtime),
                    XDG_CONFIG_HOME=str(home/'config'), XDG_DATA_HOME=str(home/'data'), XDG_CACHE_HOME=str(home/'cache'))
    xvfb = HOST['launch'](stack, output/'xvfb.log', ['Xvfb', display, '-screen', '0', '1600x1000x24',
                          '-nolisten', 'tcp', '-auth', auth, '-noreset'], host_env, pass_fds=(lease.fd,))
    wait_xserver(xvfb, lease.number)
    paths = snapshot_xserver_paths(xvfb, lease.number)

    def close_display():
        HOST['stop'](xvfb)
        assert cleanup_xserver_paths(xvfb, paths)

    stack.callback(close_display)
    config = runtime/'sway.conf'
    config.write_text('xwayland disable\noutput * mode 1600x1000\ndefault_border none\n'
                      'focus_follows_mouse no\n'
                      f'for_window [app_id="{TARGET}"] floating enable, resize set 160 120, move position 1400 780\n')
    sway_env = dict(host_env, LD_LIBRARY_PATH=str(libraries), WLR_BACKENDS='x11',
                    WLR_RENDERER='pixman', WLR_X11_OUTPUTS='1')
    version = subprocess.check_output([sway, '--version'], env=sway_env, text=True, timeout=5).strip()
    compositor = HOST['launch'](stack, output/'sway.log', [sway, '--config', config], sway_env)

    def host_window():
        if compositor.poll() is not None:
            raise RuntimeError('Sway exited; see sway.log')
        tree = subprocess.check_output(['xwininfo', '-root', '-tree'], env=host_env, text=True, timeout=5)
        return re.search(r'^\s+(0x[0-9a-f]+)\s+.*\b1600x1000\+\d+\+\d+', tree, re.MULTILINE)

    def send(*commands):
        subprocess.run(['xdotool', *map(str, commands)], env=host_env, check=True, timeout=5)

    socket = wait(lambda: next((p for p in runtime.glob('wayland-*') if p.is_socket()), None),
                  'Sway Wayland socket')
    window = int(wait(host_window, 'Sway X11 host window')[1], 16)
    send('windowmove', window, 0, 0, 'windowfocus', '--sync', window)
    client = build_client(runtime/'build')
    target = stack.enter_context(SelectionFixture(client, dict(runtime=str(runtime), wayland_display=socket.name),
                                                 output, app_id=TARGET))
    target.wait(lambda state: state.get('keyboard_focus'), 'target initially has native Wayland focus')

    profile = runtime/'firefox-profile'
    profile.mkdir(mode=0o700)
    (profile/'user.js').write_text('user_pref("browser.shell.checkDefaultBrowser", false);\n'
                                 'user_pref("browser.aboutwelcome.enabled", false);\n'
                                 'user_pref("browser.preonboarding.enabled", false);\n'
                                 'user_pref("termsofuse.bypassNotification", true);\n'
                                 'user_pref("browser.startup.homepage_override.mstone", "ignore");\n')
    connection = runtime/'connection.html'
    connection.touch(mode=0o600)
    connection.write_text('<script>location.replace('+json.dumps(url)+')</script>')
    browser_env = dict(host_env, WAYLAND_DISPLAY=socket.name,
                       GDK_BACKEND='wayland', MOZ_ENABLE_WAYLAND='1', WAYLAND_DEBUG='client')
    for name in ('DISPLAY', 'XAUTHORITY', 'LD_LIBRARY_PATH'):
        browser_env.pop(name, None)
    trace = output/'firefox-wayland.log'
    HOST['launch'](stack, trace, [binary, '--no-remote', '--new-instance', '--profile', profile,
                                connection.as_uri()], browser_env)
    return send, target, trace, version, lambda: capture(display, auth, output/'focus-failure.png', window)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sway_runtime', type=Path, help='private extracted Sway and dependencies')
    parser.add_argument('firefox', type=Path)
    parser.add_argument('--expect-blur', choices=('delivered', 'missed'), required=True)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    binary = args.firefox.resolve(strict=True)
    output = Path(tempfile.mkdtemp(prefix='firefox-wayland-focus-', dir=ROOT/'.local/verification'))
    print(output, flush=True)
    home = output/'home'
    home.mkdir(mode=0o700)
    run = output/'session'
    product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, checks=[], expected_blur=args.expect_blur,
                  candidate={key: bundle[key] for key in ('name', 'commit', 'payload')},
                  firefox=subprocess.check_output([binary, '--version'], text=True, timeout=5).strip(),
                  firefox_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = list(map(path_identity, references))

    def record(name, **evidence):
        result['checks'].append(dict(name=name, **evidence))
        print(name, flush=True)

    try:
        with launch(run, home, None, remote=True, extra_args=('--with-gtk',)) as (process, session), \
                ControlClient(session['runtime']) as control, \
                tempfile.TemporaryDirectory(prefix='luma-firefox-reference-') as temporary, ExitStack() as stack:
            core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert core == product/'target'/bundle['profile']/'luma-compositor'
            result['core_sha256'] = session['compositor_build']['sha256']
            url = (run/'remote-url').read_text().strip()
            send, target, trace, result['sway'], capture_failure = reference_browser(
                stack, Path(temporary), args.sway_runtime.resolve(), binary, output, url)
            wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'active',
                 'Wayland Firefox has an authenticated remote connection', 20)
            wait(lambda: not target.state()['keyboard_focus'], 'Firefox initially receives focus')
            try:
                exercise(send, target, run, control, trace, record, args.expect_blur)
            except AssertionError:
                capture_failure()
                result['failure_windows'] = [{key: window[key] for key in ('title', 'x', 'y', 'width', 'height', 'active')}
                                             for window in control.state()['state']['windows'] if window['visible']]
                raise
        assert process.returncode == 0 and list(map(path_identity, references)) == original
        record('private reference and remote sessions exit and leave the shared display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (output/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
