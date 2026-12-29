#!/usr/bin/env python3
"""Verify real XWayland replacement in a private running desktop session."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import signal
import subprocess
import sys
import time
import traceback

from application_model import install_fixture_entry
from control_client import ControlClient
from gtk3_runtime import apply as apply_gtk3
from stock_ime_runtime import default_runtime as default_ime_runtime
from validation import path_identity, pin_paths, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--case', choices=('restore', 'limit', 'core-exit', 'ime', 'reconnect'), default='restore')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.case == 'reconnect' and not args.remote_input:
        parser.error('--case reconnect requires --remote-input')
    recover_ime = args.case == 'ime'
    product, launcher, bundle = ROOT, None, None
    if args.installed_bundle:
        from releasectl import Releases

        releases = Releases(Path(args.installed_bundle[0]))
        name = args.installed_bundle[1]
        product, bundle = releases.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        verify_compositor = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
    helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    base = ROOT/'.local/verification'/f'xwayland-restart-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run, home = base/'session', base/'home'
    home.mkdir(parents=True, mode=0o700)
    paths = {Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1')}
    sources = [product/p for p in ('scripts/run-session.py', 'scripts/xwayland_supervision.py',
                                   'scripts/sessionctl.py', 'dependencies/smithay/source.json',
                                   'dependencies/smithay/0035-xwayland-recovery-inputs.patch',
                                   'scripts/verify-xwayland-restart.py')]
    if recover_ime:
        sources.extend(product/p for p in ('scripts/launch-ime.py', 'scripts/restore-x11-ime.py'))
        ime_runtime = bundle.get('ime', {}).get('runtime') if bundle else default_ime_runtime(product)
        if ime_runtime:
            sources.extend(product/p for p in ('scripts/stock_ime_runtime.py', 'dependencies/ime-stock-files.sha256'))
            if ime_runtime == 'backports':
                sources.extend(product/p for p in ('dependencies/ime-backports-packages.sha256',
                                                    'dependencies/ime-backports-runtime.sha256'))
        else:
            sources.extend(product/p for p in ('scripts/fcitx_classicui_runtime.py',
                                               'dependencies/fcitx5/0001-finish-cairo-device-before-xcb-disconnect.patch'))
    sources.extend(sorted((product/'crates/luma-compositor/src').rglob('*.rs')))

    def fingerprints():
        return {str(p.relative_to(product)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}

    original_sources = fingerprints()
    result = dict(case=args.case, remote=args.remote_input, checks=[], sources=original_sources,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    terminal = {}
    remote = None

    def record(name, **fields):
        result['checks'].append(dict(name=name, **fields))
        print(name, flush=True)

    try:
        with ExitStack() as resources:
            # A headless devbox may have no :1. Existing inodes stay pinned
            # and absent paths must still be absent after the test.
            references = resources.enter_context(pin_paths(p for p in paths if path_identity(p) is not None))
            for path in paths:
                references.setdefault(path, None)
            ime_flags = ('--with-ime', '--with-x11-ime') if recover_ime else ()
            with helpers['launch'](run, home, None, remote=args.remote_input,
                                   extra_args=('--with-x11', '--with-gtk', *ime_flags), session_root=product,
                                   launcher=launcher) as (process, session):
                if bundle:
                    verify_compositor(session, product, bundle)
                    result['installed_bundle'] = dict(commit=bundle['commit'], name=name)
                    record('the original compositor is running from the installed bundle')
                result['compositor_build'] = session['compositor_build']
                result['display'] = session['xwayland_display']
                display = result['display'][1:]
                display_paths = (Path(f'/tmp/.X{display}-lock'), Path(f'/tmp/.X11-unix/X{display}'))
                retained_paths = [resources.enter_context(pin_paths(display_paths))]
                generations = result['generations'] = []

                def manifest():
                    return helpers['read'](run/'session.json')

                with ControlClient(session['runtime']) as control:
                    if args.remote_input:
                        remote = RemoteInput(session, run, control)
                    desk = helpers['Desktop'](run, session, control, remote)
                    epoch = control.epoch

                    def window(title):
                        return next((w for w in desk.state()['windows'] if w['title'] == title
                                     and w['mapped'] and w['buffer']), None)

                    def activate(title):
                        w = wait(lambda: window(title), title + ' is mapped')
                        activate_window_menu(control, run, w['id'], desk.send)
                        return w

                    def edit_entry(kind, title, keys, expected, *, button=1):
                        w = activate(title)
                        geometry = wait(lambda: helpers['read'](run/f'{kind}-geometry.json').get('entry'),
                                        'GTK entry geometry')
                        x, y, width, height = geometry
                        offset = w['geometry_offset']
                        scale = desk.state()['outputs'][0]['scale']
                        desk.send('mousemove', round((w['x']-offset['x']+x+width/2)*scale),
                                  round((w['y']-offset['y']+y+height/2)*scale), 'click', button)
                        if keys:
                            desk.send(*keys)
                        wait(lambda: helpers['read'](run/f'{kind}-state.json').get('text') == expected,
                             f'{kind} receives {expected}')

                    def capture_generation(state):
                        pid = state['xwayland_pid']
                        assert isinstance(pid, int) and state['xwayland_status'] == 'running', state
                        fd = os.pidfd_open(pid)
                        resources.callback(os.close, fd)
                        info = Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()
                        assert int(info[1]) == session['compositor_pid']
                        assert not select.select([fd], [], [], 0)[0]
                        generation = state['xwayland_generation']
                        assert isinstance(generation, int)
                        generations.append(dict(pid=pid, start_ticks=int(info[19]), generation=generation))
                        return fd, generation

                    def kill_server(fd):
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                        wait(lambda: select.select([fd], [], [], 0)[0], 'original XWayland process exits')

                    def wait_replacement(generation):
                        def recovered():
                            current = manifest()
                            return current if (current['xwayland_status'] == 'running'
                                               and current['xwayland_generation'] > generation) else None

                        replacement = wait(recovered, 'XWayland is running with a newer generation', 8)
                        assert replacement['compositor_pid'] == session['compositor_pid']
                        assert replacement['xwayland_display'] == session['xwayland_display']
                        assert replacement['xwayland_authority'] == session['xwayland_authority']
                        assert control.epoch == epoch and desk.state()['xwayland_display'] == int(display)
                        if remote:
                            lease = control.request('remote_input_status')['remote_input']
                            assert lease['phase'] == 'active' and lease['browser_lease'] == remote.lease
                        retained_paths.append(resources.enter_context(pin_paths(display_paths)))
                        return capture_generation(replacement)

                    def restart(fd, generation):
                        kill_server(fd)
                        return wait_replacement(generation)

                    notes_title = 'Luma Notes'
                    gtk_title = 'Luma GTK Probe'
                    x11_title = 'Luma X11 Probe'
                    original_x11 = wait(lambda: window(x11_title), 'original X11 window')
                    note = activate(notes_title)
                    desk.send('type', '--clearmodifiers', '--', 'before-X11-loss')
                    input_log = run/'input.txt'
                    wait(lambda: input_log.exists() and input_log.read_text() == 'before-X11-loss',
                         'original Notes receives input')
                    fd, generation = capture_generation(session)
                    note_text = 'before-X11-loss'

                    if recover_ime:
                        ime_pid = session['ime_pid']
                        if session.get('stock_ime'):
                            from stock_ime_runtime import observe_daemon

                            runtime = Path(session.get('ime_backports_root') or '/')
                            result['system_fcitx'] = observe_daemon(ime_pid, runtime, xim=True)
                        else:
                            classicui = runpy.run_path(str(product/'scripts/fcitx_classicui_runtime.py'))['load']()
                            module = classicui/'libclassicui.so'
                            maps = Path('/proc', str(ime_pid), 'maps').read_text()
                            assert any(line.endswith(str(module)) for line in maps.splitlines())
                            result['classicui_sha256'] = hashlib.sha256(module.read_bytes()).hexdigest()
                        qt_ime = run/'qt-ime.json'
                        wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'native Fcitx keyboard grab')
                        desk.send('key', 'ctrl+space')
                        desk.send('type', '--clearmodifiers', '--', 'nihao')
                        def composing():
                            return helpers['read'](qt_ime).get('preedit', '').replace(' ', '') == 'nihao'

                        wait(composing, 'native Notes has an uncommitted Pinyin composition')
                        fd, generation = restart(fd, generation)
                        assert window(x11_title) is None
                        env = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])

                        def xim_registered():
                            reply = subprocess.run(['xprop', '-root', 'XIM_SERVERS'], env=env,
                                                   capture_output=True, text=True, timeout=3)
                            return reply.returncode == 0 and '@server=fcitx' in reply.stdout

                        wait(xim_registered, 'the original Fcitx publishes XIM on the replacement server')
                        assert manifest()['ime_pid'] == desk.state()['input_method_pid'] == ime_pid
                        assert composing() and input_log.read_text() == note_text
                        assert window(notes_title)['id'] == note['id']
                        desk.send('key', 'space')
                        note_text += '你好'
                        wait(lambda: input_log.read_text() == note_text, 'native Notes commits the original composition')
                        # The Launcher shares the active Wayland input method.
                        # Return to Latin before typing a desktop ID into it.
                        desk.send('key', 'ctrl+space')
                        record('XWayland recovery restores XIM without interrupting the original Wayland preedit')

                    if args.case == 'limit':
                        for _ in range(3):
                            fd, generation = restart(fd, generation)
                        kill_server(fd)
                        wait(lambda: manifest()['xwayland_status'] == 'restart_limited',
                             'repeated XWayland failures reach the retry limit')
                        assert manifest()['xwayland_pid'] is None and desk.state()['xwayland_display'] is None
                        time.sleep(1)
                        assert manifest()['xwayland_status'] == 'restart_limited'
                        assert [row['generation'] for row in generations] == list(
                            range(generations[0]['generation'], generations[0]['generation']+4))
                        record('three retries replace the X11 server and a fourth failure leaves it stopped')
                        stopped_note = activate(notes_title)
                        assert (stopped_note['id'], stopped_note['pid']) == (note['id'], note['pid'])
                        desk.send('type', '--clearmodifiers', '--', '-while-X11-stopped')
                        note_text += '-while-X11-stopped'
                        wait(lambda: input_log.read_text() == note_text, 'the original Notes works with XWayland stopped')
                        assert manifest()['xwayland_status'] == 'restart_limited'
                        retry = [sys.executable, str(product/'scripts/sessionctl.py'), str(run), 'restart-xwayland']
                        subprocess.run(retry, check=True, capture_output=True, timeout=5)
                        fd, generation = wait_replacement(generation)
                        command = subprocess.run(retry, capture_output=True, timeout=5)
                        assert command.returncode != 0 and b'not waiting for a retry' in command.stderr
                        record('sessionctl explicitly restores XWayland after the retry limit')
                    else:
                        if not recover_ime:
                            edit_entry('gtk', gtk_title, ('type', '--clearmodifiers', '--', 'wayland-clipboard'),
                                       'wayland-clipboard')
                            clipboard = control.request('metrics')['clipboard_generation']
                            desk.send('key', 'ctrl+a', 'ctrl+c')
                            wait(lambda: control.request('metrics')['clipboard_generation'] > clipboard,
                                 'Wayland clipboard offer')
                            edit_entry('gtk', gtk_title, ('key', 'ctrl+a', 'BackSpace', 'type', '--clearmodifiers',
                                                          '--', 'wayland-primary'), 'wayland-primary')
                            primary = control.request('metrics')['primary_generation']
                            desk.send('key', 'ctrl+a')
                            wait(lambda: control.request('metrics')['primary_generation'] > primary, 'Wayland primary offer')
                            selections = control.request('metrics')
                            if args.case == 'reconnect':
                                activate(x11_title)
                                wait(lambda: (view := window(x11_title)) and view['active'],
                                     'the original X11 window has keyboard focus')
                                desk.send('keydown', 'Shift_L')
                                wait(lambda: (state := control.request('metrics'))['keyboard_pressed_count'] == 1
                                     and state['keyboard_modifiers']['shift'], 'the original remote seat holds Shift')
                                prior = remote
                                prior.socket.close()
                                prior.socket = None
                                remote = None

                                def old_link_fenced():
                                    state = control.request('remote_input_status')['remote_input']
                                    if state['phase'] == 'fenced' and state['terminal_count'] == prior.active['terminal_count'] + 1:
                                        return state

                                retired = wait(old_link_fenced, 'the dropped remote transport reaches its terminal')
                                assert window(x11_title)['id'] == original_x11['id']
                                fd, generation = restart(fd, generation)
                                assert window(x11_title) is None
                                assert not any(w['active'] for w in desk.state()['windows'])
                                remote = RemoteInput(session, run, control, cookie=prior.cookie)
                                desk.remote = remote
                                assert remote.lease != prior.lease
                                assert remote.active['lease_generation'] > prior.active['lease_generation']
                                assert remote.active['terminal_count'] == retired['terminal_count']
                                state = control.request('metrics')
                                assert state['keyboard_pressed_count'] == state['keyboard_forwarded_pressed_count'] == 0
                                modifiers = state['keyboard_modifiers']
                                assert not modifiers['shift'] and not modifiers['serialized']['depressed']
                                assert not any(w['active'] for w in desk.state()['windows'])
                                assert input_log.read_text() == note_text
                                desk.send('key', 'q')
                                record('a new lease reconnects with neutral keys and no focus after transport and X11 loss',
                                       old_window=original_x11['id'], previous_lease=prior.active['lease_generation'],
                                       new_lease=remote.active['lease_generation'],
                                       terminal_count=retired['terminal_count'], recovered_generation=generation)
                            else:
                                fd, generation = restart(fd, generation)
                            assert window(x11_title) is None
                            for key in ('clipboard_generation', 'primary_generation'):
                                assert control.request('metrics')[key] == selections[key]
                            record('the original X11 window is retired and the new server keeps the display, cookie and native selections')

                        desktop = 'org.luma.X11RecoveryProbe.desktop'
                        compat = product/'.local/compat/usr/lib'
                        settings = dict(GDK_BACKEND='x11', LUMA_GTK_TITLE='Luma Recovered X11 Probe',
                                        LUMA_GTK_STATE_LOG=str(run/'recovered-state.json'),
                                        LUMA_GTK_GEOMETRY_LOG=str(run/'recovered-geometry.json'),
                                        PYTHONPATH=str(compat/'python3/dist-packages'),
                                        GI_TYPELIB_PATH=str(compat/'x86_64-linux-gnu/girepository-1.0'),
                                        LD_LIBRARY_PATH=str(compat/'x86_64-linux-gnu'))
                        apply_gtk3(settings, session['gtk3_runtime'])
                        if recover_ime:
                            settings['GTK_IM_MODULE'] = 'xim'

                        install_fixture_entry(run/'data', desktop, 'X11 Recovery Probe',
                            ['/usr/bin/env', *(key+'='+value for key, value in settings.items()),
                             '/usr/bin/python3', str(product/'tests/clients/gtk_probe.py')],
                            visible=True, app_ids=[original_x11['app_id']])
                        desk.open_app('X11 Recovery Probe', original_x11['app_id'], desktop_id=desktop)
                        title = 'Luma Recovered X11 Probe'
                        recovered = activate(title)
                        assert recovered['backend'] == 'x11' and recovered['pid'] != original_x11['pid']
                        assert int(recovered['xwayland_generation']) == generation
                        if recover_ime:
                            edit_entry('recovered', title, (), '')
                            desk.send('key', 'ctrl+space')
                            desk.send('type', '--clearmodifiers', '--', 'nihao')

                            def x11_candidates():
                                return next((w for w in desk.state()['windows']
                                             if w['title'] == 'Fcitx5 Input Window' and w['backend'] == 'x11'
                                             and w['visible'] and w['buffer']
                                             and (w['x11_owner'] or {}).get('pid') == ime_pid), None)

                            candidate = wait(x11_candidates, 'replacement server renders the original IME candidate')
                            assert int(candidate['xwayland_generation']) == generation
                            assert not desk.state()['input_method_keyboard_grabbed']
                            desk.send('key', '1')
                            wait(lambda: helpers['read'](run/'recovered-state.json').get('text') == '你好',
                                 'the replacement X11 Gtk entry commits Chinese')
                            record('a fresh X11 app presents candidates from the original Fcitx and commits Chinese')
                            desk.send('type', '--clearmodifiers', '--', 'ceshi')
                            wait(x11_candidates, 'the recovered X11 app starts another composition')
                            fd, generation = restart(fd, generation)
                            wait(xim_registered, 'Fcitx re-registers again with its original PID')
                            assert manifest()['ime_pid'] == desk.state()['input_method_pid'] == ime_pid
                            assert window(title) is None and not x11_candidates()
                            assert helpers['read'](run/'recovered-state.json').get('text') == '你好'
                            record('another server loss withdraws its X11 candidate without committing stale text')
                        else:
                            if args.case == 'reconnect':
                                # The prior key pulse precedes the Launcher request on the same connection.
                                assert helpers['read'](run/'gtk-state.json').get('text') == 'wayland-primary'
                            edit_entry('recovered', title, (), 'wayland-primary', button=2)
                            edit_entry('recovered', title, ('key', 'ctrl+a', 'ctrl+v'), 'wayland-clipboard')
                            edit_entry('recovered', title, ('type', '--clearmodifiers', '--', '-new'), 'wayland-clipboard-new')
                            clipboard = control.request('metrics')['clipboard_generation']
                            desk.send('key', 'ctrl+a', 'ctrl+c')
                            wait(lambda: control.request('metrics')['clipboard_generation'] > clipboard,
                                 'the replacement X11 client publishes the clipboard before focus moves')
                            edit_entry('gtk', gtk_title, ('key', 'ctrl+a', 'ctrl+v'), 'wayland-clipboard-new')
                            record('the normal Launcher opens an X11 app on the replacement and both clipboard directions work')

                    current_note = activate(notes_title)
                    assert (current_note['id'], current_note['pid']) == (note['id'], note['pid'])
                    desk.send('type', '--clearmodifiers', '--', '-still-usable')
                    wait(lambda: input_log.read_text() == note_text+'-still-usable',
                         'original Notes still accepts text')
                    if remote:
                        assert control.request('remote_input_status')['remote_input']['browser_lease'] == remote.lease
                    record('the original native window and input session survive the X11 failures')

                    if args.case == 'core-exit':
                        corefd = os.pidfd_open(session['compositor_pid'])
                        try:
                            signal.pidfd_send_signal(corefd, signal.SIGKILL)
                        finally:
                            os.close(corefd)
                        if remote:
                            wait(lambda: not remote.socket.thread.is_alive(), 'Core loss closes the original RFB connection')
                        assert process.wait(timeout=18) == 1
                        wait(lambda: select.select([fd], [], [], 0)[0], 'the replaced XWayland dies with its compositor')
                        terminal = manifest()
                        assert terminal['session_failure']['component'] == 'compositor'
                    elif remote:
                        assert remote.close(control) is not None
            terminal = helpers['read'](run/'session.json')
            assert terminal['xwayland_status'] == 'stopped' and terminal['xwayland_pid'] is None
            assert terminal['session_status'] == ('failed' if args.case == 'core-exit' else 'stopped')
            assert all(path_identity(path) != stamp for observed in retained_paths for path, stamp in observed.items())
            assert all(path_identity(path) == stamp for path, stamp in references.items())
            assert original_sources == fingerprints()
            if bundle:
                assert releases.validate(name)[1] == bundle
                result['installed_bundle']['sealed_after_run'] = True
            record('private display resources are retired and the reference display is unchanged')
            result['passed'] = True
    except Exception:
        result.update(passed=False, error=traceback.format_exc())
        print(result['error'], file=sys.stderr)
    finally:
        if remote and remote.socket:
            remote.socket.close()
        result['terminal'] = terminal
        run.mkdir(exist_ok=True, mode=0o700)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(run)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
