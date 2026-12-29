#!/usr/bin/env python3
"""Prove system shortcuts run before a real stalled native IME handshake queue.

SIGSTOP targets only the newly launched private session's Notes process. Escape
must retain its Ctrl+Space/text queue, while confirmation must discard that queue
before another editable client gains focus. Both paths use real XTest keys.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import display_retired, path_identity, pin_paths, verifier_session_env, wait, x11_display_paths
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'scripts/run-session.sh', ROOT/'scripts/run-session.py', ROOT/'scripts/env.sh',
             ROOT/'scripts/application_model.py', ROOT/'scripts/application_service.py',
             ROOT/'scripts/application_process.py', ROOT/'scripts/desktop_catalog.py',
             ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py', ROOT/'scripts/validation_dock.py',
             ROOT/'scripts/capture.py',
             ROOT/'scripts/qt_runtime.py', ROOT/'shell/main.py', ROOT/'shell/Probe.qml', ROOT/'shell/Shell.qml',
             ROOT/'dependencies/smithay/source.json', *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    args = parser.parse_args()
    run = (args.output_dir or ROOT/'.local/verification'/
           f'switcher-ime-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    result = dict(scope='native Qt handshake paused with real Ctrl+Space/text pending during W09',
                  source_sha256=hashes(), gpu_validation=False, checks=[],
                  limitations=['US layout, owned Qt clients and pinned Fcitx; no GPU latency claim',
                               'This fault pauses the native client, not Fcitx itself'])
    resources = ExitStack()
    paths = x11_display_paths(':1')
    references = resources.enter_context(pin_paths(p for p in paths if path_identity(p) is not None))
    for path in paths:
        references.setdefault(path, None)
    process = other = session = control = None
    supervisor_fd = note_fd = None
    paused = False
    held = set()
    display_paths = {}
    current_check = 'private session startup'

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(name, flush=True)

    try:
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-ime',
                                    '--output-dir', str(run)], cwd=ROOT, env=verifier_session_env(),
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError('Session exited before readiness: '+process.communicate()[0].decode(errors='replace'))
            return (run/'session.json').exists()
        wait(ready, 'private IME switcher session', 40)
        session = read_json(run/'session.json')
        assert session['display'] != ':1' and session['session_pid'] == process.pid
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      ime_versions=session['ime_versions'],
                      running_compositor_sha256=digest(Path('/proc', str(session['compositor_pid']), 'exe')))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        supervisor_fd = os.pidfd_open(session['session_pid'])
        note_fd = os.pidfd_open(session['demo_pid'])
        display_paths = resources.enter_context(pin_paths(x11_display_paths(session['display'])))
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        control = ControlClient(session['runtime'])

        def state():
            return control.state()['state']

        def metrics():
            return control.request('metrics')

        def gate():
            return metrics()['ime_gate']

        def note(second=False):
            return read_json(run/('other-ime.json' if second else 'qt-ime.json'))

        def window(pid):
            return next((w for w in state()['windows'] if w['pid'] == pid and w['mapped'] and w['buffer']), None)

        def activate(pid):
            value = wait(lambda: window(pid), 'owned editable window')
            if not value['active']:
                activate_window_menu(control, run, value['id'], ev)
            target = wait(lambda: w if (w := window(pid)) and w['active'] else None, 'core focus changed')
            ev('mousemove', target['x']+100, target['y']+180, 'click', 1)

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
            subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        def down(key):
            ev('keydown', key); held.add(key)

        def up(key):
            ev('keyup', key); held.discard(key)

        def tap(key):
            down(key); up(key)

        def clean():
            def check():
                value = metrics(); g, s = value['ime_gate'], value['system_keys']
                return (g['pending_keys'] == g['suppressed_keys'] == value['keyboard_pressed_count']
                        == s['physical_keys'] == s['consumed_keys'] == s['pending_prefix'] == 0
                        and not s['gesture'] and not s['passthrough'] and value)
            return wait(check, 'all seat/IME/system input state cleared', 5)

        def pause_note():
            nonlocal paused
            signal.pidfd_send_signal(note_fd, signal.SIGSTOP); paused = True
            wait(lambda: '\nState:\tT' in Path('/proc', str(session['demo_pid']), 'status').read_text(),
                 'owned Qt stopped', 3)

        def resume_note():
            nonlocal paused
            signal.pidfd_send_signal(note_fd, signal.SIGCONT); paused = False

        def begin_queue(text):
            ev('mousemove', 1200, 20, 'click', 1)
            wait(lambda: not note()['focused'] and not state()['input_method_keyboard_grabbed'],
                 'native editor deactivated')
            target = window(session['demo_pid'])
            pause_note()
            # The editor is still the top window after the desktop click.
            # The compositor can focus it even while that client is stopped.
            ev('mousemove', target['x']+100, target['y']+180, 'click', 1)
            wait(lambda: window(session['demo_pid'])['active'], 'stopped editor has keyboard focus')
            ev('key', '--delay', 0, 'ctrl+space')
            ev('type', '--delay', 0, '--', text)
            value = wait(lambda: (g := gate())['pending_keys'] >= 3+len(text)*2 and g,
                         'real Ctrl+Space/text pending in handshake gate', .5)
            assert value['pending_age_ms'] < value['wait_limit_ms'], value
            return value

        def preview(before):
            started = time.monotonic()
            down('Super_L'); tap('Tab')
            current = wait(lambda: (s := state()['switcher'])['active'] and s,
                           'system shortcut bypasses stalled IME gate', .5)
            after = gate()
            assert after['pending_keys'] == before['pending_keys'], (before, after)
            assert after['counters']['timeout'] == before['counters']['timeout'], (before, after)
            assert after['pending_age_ms'] < after['wait_limit_ms'], after
            assert window(session['demo_pid'])['active']
            entry = next(e for e in current['entries'] if e['id'] == current['selected'])
            assert entry['window'] == window(other.pid)['id'], current
            return dict(seconds=time.monotonic()-started, switcher=current, gate=after)

        ev('windowfocus', '--sync', session['host_window'])
        activate(session['demo_pid'])
        wait(lambda: note().get('focused'), 'initial Notes editor')
        wait(lambda: state()['input_method_keyboard_grabbed'], 'initial input method grab')
        environment = dict(item.split('=', 1) for item in Path('/proc', str(session['demo_pid']), 'environ')
                           .read_text().split('\0') if '=' in item)
        environment.update(LUMA_IME_STATE_LOG=str(run/'other-ime.json'), LUMA_TEST_INPUT_LOG=str(run/'other-input.txt'))
        with (run/'other.log').open('wb') as log:
            other = subprocess.Popen([str(ROOT/'.local/venv/bin/python'), 'shell/main.py', '--demo'],
                                     cwd=ROOT, env=environment, stdout=log, stderr=log, start_new_session=True)
        result['other_pid'] = other.pid
        activate(other.pid)
        wait(lambda: note(True).get('focused'), 'second independent editable client')
        activate(session['demo_pid'])
        wait(lambda: note()['focused'] and state()['input_method_keyboard_grabbed'], 'original editor ready')
        clean()

        current_check = 'Escape retains the existing pending queue'
        before_text = note()['text']
        pending = begin_queue('nihao')
        observed = preview(pending)
        tap('Escape'); up('Super_L')
        canceled = gate()
        assert not state()['switcher']['active'] and window(session['demo_pid'])['active']
        assert canceled['pending_keys'] == pending['pending_keys'], (pending, canceled)
        assert canceled['counters']['discarded_keys'] == pending['counters']['discarded_keys']
        assert canceled['counters']['timeout'] == pending['counters']['timeout']
        assert canceled['pending_age_ms'] < canceled['wait_limit_ms']
        resume_note()
        wait(lambda: note()['preedit'].replace(' ', '') == 'nihao', 'preserved pending text reaches Pinyin')
        tap('space')
        wait(lambda: note()['text'] == before_text+'你好' and not note()['preedit'], 'preserved queue commits exact Chinese')
        ev('key', 'ctrl+space')
        clean()
        record('Super+Tab and Escape respond before the IME deadline and retain every queued event',
               queued=pending, preview=observed, after_escape=canceled, final_text=note()['text'])

        current_check = 'confirmation discards pending input before changing focus'
        before_text, destination_text = note()['text'], note(True)['text']
        pending = begin_queue('discarded')
        observed = preview(pending)
        up('Super_L')
        wait(lambda: not state()['switcher']['active'] and window(other.pid)['active'] and note(True)['focused'],
             'confirmation focuses the other real editor', .5)
        after = gate()
        assert after['pending_keys'] == 0, after
        assert after['counters']['discarded_keys'] == pending['counters']['discarded_keys']+pending['pending_keys'], (pending, after)
        assert after['counters']['timeout'] == pending['counters']['timeout'], (pending, after)
        assert note(True)['text'] == destination_text and not note(True)['preedit'], note(True)
        clean()
        ev('type', '--delay', 20, '--', 'fresh')
        wait(lambda: note(True)['text'] == destination_text+'fresh' and not note(True)['preedit'], 'new target receives only fresh text')
        resume_note()
        wait(lambda: not note()['focused'], 'old editor consumes its eventual leave')
        deadline = time.monotonic()+.3
        while time.monotonic() < deadline:
            assert note()['text'] == before_text and not note()['preedit'], note()
            assert note(True)['text'] == destination_text+'fresh' and not note(True)['preedit'], note(True)
            time.sleep(.02)
        final = clean()
        capture(session['display'], session['xauthority'], run/'pending-confirm.png', session['host_window'])
        record('confirmation discards the old queue and reconciles Ctrl before focus; only fresh text reaches the new client',
               queued=pending, preview=observed, after_confirm=after,
               origin=note(), destination=note(True), final_metrics=final, observation_ms=300)
        result['passed'] = True
    except (Exception, KeyboardInterrupt) as error:
        result.update(passed=False, failed_check=current_check, error=str(error), traceback=traceback.format_exc())
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
            except Exception as failure:
                result['failure_snapshot_error'] = str(failure)
        if session:
            try:
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure:
                result['capture_error'] = str(failure)
    finally:
        if paused and note_fd is not None:
            try:
                signal.pidfd_send_signal(note_fd, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if session:
            for key in list(held):
                try:
                    up(key)
                except Exception:
                    pass
        if control:
            control.close()
        if other and other.poll() is None:
            other.terminate()
            try:
                other.wait(timeout=5)
            except subprocess.TimeoutExpired:
                other.kill(); other.wait(timeout=3)
        if process:
            if process.poll() is None:
                if supervisor_fd is not None:
                    try:
                        signal.pidfd_send_signal(supervisor_fd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    process.terminate()
            try:
                output, _ = process.communicate(timeout=20)
                result['session_exit_code'] = process.returncode
                run.mkdir(parents=True, exist_ok=True)
                (run/'launcher.log').write_bytes(output)
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Session supervisor did not finish within 20 seconds'
        for fd in (note_fd, supervisor_fd):
            if fd is not None:
                os.close(fd)
        if session:
            pids = [value for key, value in session.items() if key.endswith('_pid') and isinstance(value, int)]
            pids += [process.pid]+([other.pid] if other else [])
            def cleaned():
                return (not Path(session['runtime']).exists()
                        and all(not Path('/proc', str(pid)).exists() for pid in pids)
                        and display_retired(display_paths)[0])
            deadline = time.monotonic()+2
            while not cleaned() and time.monotonic() < deadline:
                time.sleep(.02)
            result.update(cleanup=cleaned(), owned_pids=pids,
                          remaining_pids=[pid for pid in pids if Path('/proc', str(pid)).exists()],
                          remaining_owned_display_paths=[str(path) for path, identity in display_paths.items()
                                                         if path_identity(path) == identity])
        else:
            result['cleanup'] = process is None or process.poll() is not None
        result['sources_unchanged'] = hashes() == result['source_sha256']
        result['reference_display_unchanged'] = all(path_identity(p) == identity for p, identity in references.items())
        resources.close()
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_display_unchanged'])
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
    print(json.dumps(dict(run=str(run), passed=result['passed'], checks=len(result['checks']),
                          failed_check=result.get('failed_check'), cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
