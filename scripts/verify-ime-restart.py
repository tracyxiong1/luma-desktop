#!/usr/bin/env python3
"""Verify recovery during an uncommitted composition in an actual editor."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import signal
import tempfile
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput
from validation_shell_supervision import pause_shell, presented_shell, send_owned

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def replace_shell(desk, product, *, installed, while_starting):
    control, run = desk.control, desk.run
    old, _, _, old_generation = wait(lambda: presented_shell(control, run), 'the current Shell is presented')
    old_pid = old['shell_pid']
    epoch = control.epoch
    fd = os.pidfd_open(old_pid)
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL)

        def pending():
            session = SESSION['read'](run/'session.json')
            if session.get('shell_status') == 'restarting' and session['shell_pid'] != old_pid:
                return session['shell_pid']

        new_pid = wait(pending, 'the new Shell starts while the old one exits', 4)
        pause_shell(new_pid)
        try:
            assert select.select([fd], [], [], 0)[0]
            assert not any(w['pid'] == new_pid and w['buffer'] and w.get('shell_panel') in ('dock', 'menu_bar')
                           for w in desk.state()['windows'])
            while_starting()
        finally:
            send_owned(new_pid, signal.SIGCONT)
        current, panels, _, generation = wait(lambda: presented_shell(control, run, previous=old_pid),
                                              'replacement Shell registers and presents both panels', 5)
        assert current['shell_pid'] == new_pid and generation > old_generation and control.epoch == epoch
        assert current['shell_last_exit']['pid'] == old_pid and current['shell_last_exit']['exit_code'] == -signal.SIGKILL
        for key in ('compositor_pid', 'ime_pid', 'ime_restarts'):
            assert current[key] == old[key]
        if installed:
            assert Path('/proc', str(new_pid), 'cwd').resolve(strict=True) == product
        return dict(old_pid=old_pid, new_pid=new_pid, generation_before=old_generation,
                    generation_after=generation, ime_pid=current['ime_pid'],
                    panels={name: panels[name]['id'] for name in ('dock', 'menu_bar')})
    finally:
        os.close(fd)


def exercise(desk, product, result, client, *, shell_recovery=False):
    run, control, session = desk.run, desk.control, desk.session
    pid = session[{'qt': 'demo_pid', 'gtk': 'gtk_pid', 'chromium': 'chromium_pid'}[client]]

    def record(name, **details):
        result['checks'].append(dict(name=name, client=client, **details))
        print(f'{client}: {name}', flush=True)

    def manifest():
        return SESSION['read'](run/'session.json')

    def chromium_text():
        decoder = json.JSONDecoder()
        for line in reversed((run/'chromium.log').read_text(errors='replace').splitlines()):
            _, marker, data = line.partition('LUMA_PROBE_INPUT ')
            if marker:
                try:
                    event, _ = decoder.raw_decode(data)
                except json.JSONDecodeError:
                    continue
                if event['type'] == 'input' and event['target'] == 'entry':
                    return event['value']

    def editor():
        if client == 'chromium':
            window = application_window()
            title = window['title'] if window else ''
            composing = 'Luma Chromium composing | '
            committed = 'Luma Chromium | '
            return dict(preedit=title.removeprefix(composing) if title.startswith(composing) else '',
                        text=chromium_text() if title.startswith(committed) else None)
        return SESSION['read'](run/('qt-ime.json' if client == 'qt' else 'gtk-state.json'))

    def application_window():
        return next((row for row in desk.state()['windows']
                     if row['pid'] == pid and row['mapped'] and row['buffer']), None)

    def edit_ready():
        m = control.request('metrics')
        return m['keyboard_pressed_count'] == m['ime_gate']['pending_keys'] == m['ime_gate']['suppressed_keys'] == 0

    def compose(pinyin='nihao', *, switch_on=True):
        wait(lambda: application_window()['active'] and desk.state()['input_method_keyboard_grabbed'],
             'Fcitx grabs the actual focused editor')
        if switch_on:
            desk.send('key', 'ctrl+space')
        for key in pinyin:
            desk.send('key', key)
        wait(lambda: editor().get('preedit', '').replace(' ', '') == pinyin, 'real Pinyin composition')
        wait(lambda: application_window()['input_popups'], 'the composition has a visible candidate popup')
        wait(edit_ready, 'all composition keys have been released')

    def identity(window):
        return (window['id'], window['pid'], window['window_generation'])

    def verify_remote():
        if desk.remote:
            owner = control.request('remote_input_status')['remote_input']
            assert owner['phase'] == 'active' and owner['browser_lease'] == desk.remote.lease
            record('the same authenticated RFB connection remains active')

    original = wait(application_window, f'the original {client} window maps')
    assert original['backend'] == 'wayland', original
    activate_window(control, run, original['id'], desk.send)
    if client == 'gtk':
        geometry = wait(lambda: SESSION['read'](run/'gtk-geometry.json').get('entry'), 'real GTK entry geometry')
        desk.click(application_window(), dict(zip(('x', 'y', 'width', 'height'), geometry, strict=True)))
    elif client == 'chromium':
        window = application_window()
        scale = desk.state()['outputs'][0]['scale']
        desk.send('mousemove', round((window['x']+120)*scale), round((window['y']+150)*scale), 'click', 1)
    desk.send('key', 'ctrl+a', 'BackSpace', 'type', '--clearmodifiers', '--', 'before')
    wait(lambda: editor().get('text') == 'before', 'initial text commits before the fault')
    if shell_recovery:
        compose('ni')
        before = application_window()['input_popups']
        record('the original editor has an incomplete Pinyin sequence and a candidate', identity=identity(original),
               preedit=editor()['preedit'], popup=before)

        def composition_while_starting():
            window = application_window()
            assert identity(window) == identity(original) and window['active']
            assert window['input_popups'] == before and editor()['preedit'].replace(' ', '') == 'ni'
            desk.send('key', 'h', 'a', 'o')
            wait(lambda: editor().get('preedit', '').replace(' ', '') == 'nihao'
                 and application_window()['active'] and application_window()['input_popups'] and edit_ready(),
                 'actual input extends the original composition with the replacement still stopped', 3)
            record('the old composition accepts the remaining letters while the replacement is stopped',
                   preedit=editor()['preedit'], popup=application_window()['input_popups'])

        replacement = replace_shell(desk, product, installed=bool(result.get('bundle')),
                                    while_starting=composition_while_starting)
        window = application_window()
        assert identity(window) == identity(original) and window['active']
        assert editor()['preedit'].replace(' ', '') == 'nihao' and window['input_popups']
        record('new Shell panels present while the same editor and Fcitx composition stay active', **replacement)
        if desk.remote:
            popup = window['input_popups'][0]
            scale = desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((popup['x']+18)*scale), round((popup['y']+15)*scale), 'click', 1)
        else:
            desk.send('key', 'space')
        wait(lambda: editor().get('text') == 'before你好' and not editor().get('preedit')
             and not application_window()['input_popups'] and edit_ready(), 'the original composition commits exactly once')
        desk.send('key', 'ctrl+space', 'x')
        wait(lambda: editor().get('text') == 'before你好x' and not editor().get('preedit') and edit_ready(),
             'the same original editor receives Latin input')
        assert identity(application_window()) == identity(original) and application_window()['active']
        record('the original editor receives one Chinese commit and the subsequent Latin key', state=editor(),
               confirmation='pointer' if desk.remote else 'keyboard')
        verify_remote()
        return

    compose()
    record('the live editor holds an uncommitted Pinyin composition', identity=identity(original),
           initial_text='before', state=editor())

    def restart(old, *, paused):
        old_pid = old['ime_pid']
        descriptor = os.pidfd_open(old_pid)
        old_proc = Path(f'/proc/{old_pid}/stat')
        try:
            if paused:
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                wait(lambda: old_proc.read_text().rsplit(') ', 1)[1].startswith('T '),
                     'the owned Fcitx process stops')
            started = time.monotonic()
            SESSION['command'](run, 'restart-ime', session_root=product).check_returncode()
            if paused:
                time.sleep(.75)
                assert not select.select([descriptor], [], [], 0)[0]
                assert old_proc.read_text().rsplit(') ', 1)[1].startswith('T ')
                SESSION['command'](run, 'restart-ime', session_root=product).check_returncode()

            def replacement():
                current, state = manifest(), desk.state()
                pid = current['ime_pid']
                if (pid != old_pid and state['input_method_pid'] == pid and state['input_method_connected']
                        and state['input_method_keyboard_grabbed']):
                    return current

            try:
                current = wait(replacement, 'restart-ime attaches a replacement without resuming the original', 6)
            except AssertionError:
                result['timed_out'] = dict(client=client, ime_pid=manifest()['ime_pid'], old_pid=old_pid, paused=paused,
                                           original_exited=bool(select.select([descriptor], [], [], 0)[0]))
                raise
            assert select.select([descriptor], [], [], 0)[0]
            assert current['ime_restarts'] == old['ime_restarts'] + 1
            assert current['compositor_pid'] == session['compositor_pid'] and current['shell_pid'] == session['shell_pid']
            last = current['ime_last_exit']
            assert last['pid'] == old_pid and last['reason'] == 'restart_requested'
            assert (last['exit_code'] == -signal.SIGKILL) == paused, last
            record('the Fcitx process is replaced within the restart deadline', paused=paused,
                   elapsed_ms=round((time.monotonic() - started) * 1000), old=last, replacement=current['ime_pid'])
            return current
        finally:
            try:
                if paused and not select.select([descriptor], [], [], 0)[0]:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
            finally:
                os.close(descriptor)

    def require_retirement(text):
        def retired():
            current = editor()
            window = application_window()
            result['observed_after_restart'] = dict(client=client, editor=current, expected_text=text,
                visible_popups=len(window['input_popups']), active=window['active'])
            return (current.get('text') == text and not current.get('preedit')
                    and window['active'] and not window['input_popups'] and edit_ready())

        wait(retired, 'old preedit and candidate are withdrawn with the committed text intact')
        assert identity(application_window()) == identity(original)

    replaced = restart(manifest(), paused=True)
    require_retirement('before')
    desk.send('key', 'space')
    wait(lambda: editor().get('text') == 'before ' and not editor().get('preedit') and edit_ready(),
         'the first plain Space after replacement goes to the same editor')
    record('the old composition ends and the first Space inserts exactly one space', state=editor())
    compose()
    desk.send('key', 'space')
    wait(lambda: editor().get('text') == 'before 你好' and not editor().get('preedit') and edit_ready(),
         'fresh Pinyin commits exactly once in the original editor')
    record('a new Chinese commit reaches the original editor', state=editor())
    compose('ceshi', switch_on=False)
    record('a different uncommitted composition remains open before graceful restart', state=editor())
    restart(replaced, paused=False)
    require_retirement('before 你好')
    desk.send('key', 'x')
    wait(lambda: editor().get('text') == 'before 你好x' and not editor().get('preedit') and edit_ready(),
         'ordinary input reaches the same editor after a graceful restart')
    assert identity(application_window()) == identity(original)
    record('graceful restart discards the pending composition and preserves English input', state=editor())
    verify_remote()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--toolkits', action='store_true', help='also verify real Wayland GTK 3 and Chromium')
    parser.add_argument('--shell-recovery', action='store_true',
                        help='replace Shell during composition while keeping the original Fcitx and editor')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, manifest, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    prefix = 'ime-shell-recovery-' if args.shell_recovery else 'ime-restart-'
    base = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    clients = ('qt', 'gtk', 'chromium') if args.toolkits else ('qt',)
    result = dict(passed=False, checks=[], remote=args.remote_input, toolkits=list(clients),
                  shell_recovery=args.shell_recovery)
    result['supervisor_sha256'] = hashlib.sha256((product/'scripts/run-session.py').read_bytes()).hexdigest()
    result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if manifest:
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile')}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        flags = ['--profile', manifest['profile'] if manifest else 'release', '--with-ime']
        if args.toolkits:
            flags += ['--with-gtk', '--with-chromium']
        with launch(run, home, None, remote=args.remote_input, extra_args=flags,
                    extra_env={'LUMA_IME_WAYLAND_DEBUG': '1', 'LUMA_CHROMIUM_INPUT_TRACE': '1',
                               'LUMA_CLIENT_WAYLAND_DEBUG': 'client'}) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            if manifest:
                running = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert running == product/'target'/manifest['profile']/'luma-compositor'
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if remote and args.toolkits:
                        remote.configure_output(960, 600, 1.5)
                        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'fractional output presents')
                    result['scale'] = desk.state()['outputs'][0]['scale']
                    for client in clients:
                        result['current_toolkit'] = client
                        exercise(desk, product, result, client, shell_recovery=args.shell_recovery)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == before
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        result['reference_display_unchanged'] = [path_identity(path) for path in references] == before
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
