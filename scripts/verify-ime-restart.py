#!/usr/bin/env python3
"""Verify explicit Fcitx restart while an editor has an uncommitted composition."""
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

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, product, result):
    run, control, session = desk.run, desk.control, desk.session

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    def manifest():
        return SESSION['read'](run/'session.json')

    def editor():
        return SESSION['read'](run/'qt-ime.json')

    def note_window():
        return next((row for row in desk.state()['windows']
                     if row['pid'] == session['demo_pid'] and row['mapped'] and row['buffer']), None)

    def edit_ready():
        m = control.request('metrics')
        return m['keyboard_pressed_count'] == m['ime_gate']['pending_keys'] == m['ime_gate']['suppressed_keys'] == 0

    def compose():
        wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'Fcitx grabs the actual focused editor')
        desk.send('key', 'ctrl+space')
        for key in 'nihao':
            desk.send('key', key)
        wait(lambda: editor().get('preedit', '').replace(' ', '') == 'nihao', 'real Pinyin composition')
        wait(lambda: note_window()['input_popups'], 'the old composition has a visible candidate popup')
        wait(edit_ready, 'all composition keys have been released')

    original = wait(note_window, 'the original Notes window maps')
    activate_window(control, run, original['id'], desk.send)
    desk.send('key', 'ctrl+a', 'BackSpace', 'type', '--clearmodifiers', '--', 'before')
    wait(lambda: editor().get('text') == 'before', 'initial text commits before the fault')
    compose()
    record('the live Notes editor holds an uncommitted Pinyin composition', window=original['id'],
           process=original['pid'])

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
                result['timed_out'] = dict(ime_pid=manifest()['ime_pid'], old_pid=old_pid, paused=paused,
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

    replaced = restart(manifest(), paused=True)
    wait(lambda: not editor().get('preedit') and not note_window()['input_popups'] and edit_ready(),
         'old preedit and candidate are withdrawn')
    assert editor()['text'] == 'before'
    assert (note_window()['id'], note_window()['pid']) == (original['id'], original['pid'])
    compose()
    desk.send('key', 'space')
    wait(lambda: editor().get('text') == 'before你好' and not editor().get('preedit') and edit_ready(),
         'fresh Pinyin commits exactly once in the same Notes process')
    record('the old composition is discarded and a new Chinese commit reaches the original editor')
    restart(replaced, paused=False)
    desk.send('key', 'x')
    wait(lambda: editor().get('text') == 'before你好x' and not editor().get('preedit') and edit_ready(),
         'ordinary input reaches the same editor after a graceful restart')
    assert (note_window()['id'], note_window()['pid']) == (original['id'], original['pid'])
    if desk.remote:
        owner = control.request('remote_input_status')['remote_input']
        assert owner['phase'] == 'active' and owner['browser_lease'] == desk.remote.lease
        record('the same authenticated RFB connection remains active')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, manifest, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='ime-restart-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    result = dict(passed=False, checks=[], remote=args.remote_input)
    result['supervisor_sha256'] = hashlib.sha256((product/'scripts/run-session.py').read_bytes()).hexdigest()
    result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if manifest:
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile')}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        with launch(run, home, None, remote=args.remote_input,
                    extra_args=('--profile', manifest['profile'] if manifest else 'release', '--with-ime')) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), product, result)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == before
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
