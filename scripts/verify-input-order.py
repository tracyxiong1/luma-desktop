#!/usr/bin/env python3
"""Keep selection/deletion and native IME commits ordered under a stalled client."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from capture import capture
from control_client import ControlClient
from qt_runtime import PREFIX, PREFIX_ENV, digest, runtime_libraries
from validation import verifier_session_env, wait
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--qt-wayland', choices=('luma', 'upstream'), default='luma')
parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
parser.add_argument('--cycles', type=int, default=10)
scenario = parser.add_mutually_exclusive_group()
scenario.add_argument('--pointer-only', action='store_true', help='diagnose click/selection order independently')
scenario.add_argument('--keys-only', action='store_true', help='diagnose native key/IME order independently')
args = parser.parse_args()
assert 1 <= args.cycles <= 100
run = ROOT / '.local/verification' / f"input-order-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-ime', '--profile', args.profile,
                            '--qt-wayland', args.qt_wayland, '--output-dir', str(run)], cwd=ROOT,
                           env=verifier_session_env(dict(os.environ, LUMA_IME_WAYLAND_DEBUG='1')),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
result = {'scope': 'Qt Quick + native Wayland text-input-v3 + Fcitx Pinyin, software output',
          'qt_wayland': args.qt_wayland, 'gpu_validation': False, 'checks': []}
session = None
case = {}


def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, details, flush=True)


try:
    wait(lambda: (run / 'session.json').exists(), 'session startup', 40)
    session = json.loads((run / 'session.json').read_text())
    result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

    def ev(*values):
        subprocess.run(['xdotool', *map(str, values)], env=env, check=True, capture_output=True)

    def state():
        path = run / 'qt-ime.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def commits():
        return (run / 'ime.log').read_text().count('commit_string("你好")')

    with ControlClient(session['runtime']) as control:
        def window():
            return next((w for w in control.state()['state']['windows']
                         if w['pid'] == session['demo_pid'] and w['buffer']), None)

        w = wait(window, 'Qt startup')
        prefix = Path(os.environ.get(PREFIX_ENV) or PREFIX).expanduser()
        expected = (prefix/'lib' if args.qt_wayland == 'luma' else runtime_libraries()) / 'libQt6WaylandClient.so.6'
        mapped = {line.split()[-1] for line in Path(f"/proc/{session['demo_pid']}/maps").read_text().splitlines()
                  if 'libQt6WaylandClient.so' in line}
        assert mapped == {str(expected.resolve())}, mapped
        assert digest(expected) == session['qt_build']['library_sha256']
        record('requested Qt Wayland library is actually mapped', library_sha256=digest(expected))
        ev('windowfocus', '--sync', session['host_window'])
        wait(lambda: (run / 'shell-state.json').is_file(), 'original Shell state available')
        result['initial_activation'] = activate_window_menu(control, run, w['id'], ev)
        ev('mousemove', w['x'] + 100, w['y'] + 180, 'click', 1)
        wait(lambda: state().get('focused'), 'native text focus')
        wait(lambda: control.state()['state']['input_method_keyboard_grabbed'], 'Fcitx ready')
        ev('key', 'ctrl+space')
        ev('type', '--delay', 100, 'nihao')
        ev('key', 'space')
        wait(lambda: state().get('text') == '你好' and not state().get('preedit'), 'initial commit')

        for scale in (1.0, 1.5):
            assert control.request('set_scale', scale=scale)['status'] == 'accepted'
            wait(lambda: window()['buffer']['width'] == round(600 * scale), 'native output scale')
            for iteration in range(0 if args.keys_only else args.cycles):
                case = dict(scale=scale, pointer=True, iteration=iteration)
                # Resume with a completed pointer frame immediately followed by
                # Ctrl+A. A deferred mouse release must not undo the selection.
                w = window()
                os.kill(session['demo_pid'], signal.SIGSTOP)
                wait(lambda: '\nState:\tT' in Path(f"/proc/{session['demo_pid']}/status").read_text(),
                     'Qt stopped before click')
                try:
                    ev('mousemove', round((w['x'] + 100) * scale), round((w['y'] + 180) * scale),
                       'click', 1, 'key', '--delay', 5, 'ctrl+a')
                    time.sleep(.1)
                finally:
                    os.kill(session['demo_pid'], signal.SIGCONT)
                # Observe after the entire batch (including the pointer timer)
                # has settled, then send the deletion in a separate batch.
                time.sleep(.2)
                assert state().get('selection') == [0, 2], state()
                ev('key', '--delay', 5, 'BackSpace', 'n', 'i', 'h', 'a', 'o', 'space')
                wait(lambda: state().get('text') == '你好' and not state().get('preedit'), 'replace selected text')
            if not args.keys_only:
                record('completed click cannot undo a later select-all', scale=scale, cycles=args.cycles)
            if args.pointer_only:
                continue
            for delay in (0, 5, 30):
                for paused in (False, True):
                    for iteration in range(args.cycles):
                        case = dict(scale=scale, key_delay_ms=delay, paused=paused, iteration=iteration)
                        # A unique seed makes a lost entire sequence fail too. This
                        # setup is outside the uninterrupted sequence under test.
                        seed = f'你好{iteration + 10}'
                        ev('type', '--delay', 5, str(iteration + 10))
                        wait(lambda: state().get('text') == seed, 'distinct seed')
                        before = commits()
                        if paused:
                            os.kill(session['demo_pid'], signal.SIGSTOP)
                            wait(lambda: '\nState:\tT' in Path(f"/proc/{session['demo_pid']}/status").read_text(),
                                 'Qt stopped')
                        try:
                            # No sleep or text assertion between delete and the
                            # next composition: both must survive one dispatch batch.
                            ev('key', '--delay', delay, 'ctrl+a', 'BackSpace', 'n', 'i', 'h', 'a', 'o', 'space')
                            wait(lambda: commits() > before, 'Fcitx committed while client may be stopped')
                        finally:
                            if paused:
                                os.kill(session['demo_pid'], signal.SIGCONT)
                        wait(lambda: state().get('text') == '你好' and not state().get('preedit'),
                             f'ordered replacement {case}', 3)
                    record('selection/deletion precedes IME commit', scale=scale, key_delay_ms=delay,
                           paused=paused, cycles=args.cycles, text=state()['text'])
        capture(session['display'], session['xauthority'], run / 'ordered-text.png')
        cases = (0 if args.keys_only else 2) + (0 if args.pointer_only else 12)
        result.update(passed=True, replacements=cases * args.cycles)
except Exception as error:
    result.update(passed=False, error=str(error), case=case)
    if session:
        result['observed'] = state()
        capture(session['display'], session['xauthority'], run / 'failure.png')
    raise
finally:
    if session:
        try:
            os.kill(session['demo_pid'], signal.SIGCONT)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        stdout, stderr = process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    if run.exists():
        (run / 'launcher.log').write_bytes(stdout + stderr)
    try:
        if session:
            assert not Path(session['runtime']).exists(), 'private runtime was not cleaned'
            assert not Path(f"/proc/{session['demo_pid']}").exists(), 'Qt survived shutdown'
            assert not Path(f"/proc/{session['ime_pid']}").exists(), 'IME survived shutdown'
            record('owned Qt/IME processes and private runtime cleaned')
    except Exception as error:
        result.update(passed=False, cleanup_error=str(error))
        raise
    finally:
        if run.exists():
            (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
