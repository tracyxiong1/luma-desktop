#!/usr/bin/env python3
"""Exercise focus/IME readiness fencing with real owned Qt and Fcitx processes."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT / '.local/verification' / f"ime-gate-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-ime',
                                '--output-dir', str(run)], cwd=ROOT,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    result = {'scope': 'native Qt/Fcitx focus readiness, bounded queue and cancellation',
              'gpu_validation': False, 'checks': [],
              'compositor_sha256': hashlib.sha256((ROOT / 'target/debug/luma-compositor').read_bytes()).hexdigest()}
    session = other = sink = None
    paused = set()
    owned = set()

    def pause(pid):
        os.kill(pid, signal.SIGSTOP)
        paused.add(pid)
        wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(), 'owned process stopped')

    def resume(pid):
        os.kill(pid, signal.SIGCONT)
        paused.discard(pid)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        wait(lambda: (run / 'session.json').exists(), 'gate session', 40)
        session = json.loads((run / 'session.json').read_text())
        result['qt_runtime'] = session['qt_build']
        owned.update(session[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'ime_pid'))
        env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=env, capture_output=True, check=True)

        def app_state(second=False):
            path = run / ('other-ime.json' if second else 'qt-ime.json')
            return json.loads(path.read_text()) if path.exists() else {}

        with ControlClient(session['runtime']) as control:
            def metrics():
                return control.request('metrics')

            def counters():
                return metrics()['ime_gate']['counters']

            def window(pid):
                return next((w for w in control.state()['state']['windows'] if w['pid'] == pid and w['buffer']), None)

            def activate(pid):
                target = window(pid)
                if not target['active']:
                    action = activate_window(control, run, target['id'], ev, settle=True)
                    result.setdefault('activations', []).append(action)

            def clean_keys():
                def clean():
                    m = metrics()
                    return (m['ime_gate']['pending_keys'] == m['ime_gate']['suppressed_keys']
                            == m['keyboard_pressed_count'] == 0 and not m['keyboard_ctrl'])
                wait(clean, 'no queued, suppressed or held keys')

            def defocus():
                ev('mousemove', 1200, 100, 'click', 1)
                wait(lambda: not app_state()['focused']
                     and not control.state()['state']['input_method_keyboard_grabbed'], 'native focus left')

            def begin_paused():
                defocus()
                pause(session['demo_pid'])
                activate(session['demo_pid'])

            def queued(text='nihao'):
                ev('key', '--delay', 0, 'ctrl+space')
                ev('type', '--delay', 0, text)
                wait(lambda: metrics()['ime_gate']['pending_keys'] >= 3 + len(text) * 2, 'trigger and text queued')

            def finish_pinyin(before):
                wait(lambda: app_state()['preedit'].replace(' ', '') == 'nihao', 'complete queued preedit')
                ev('key', 'space')
                wait(lambda: app_state()['text'] == before + '你好' and not app_state()['preedit'], 'exact queued commit')
                ev('key', 'ctrl+space')
                ev('type', '--delay', 5, 'x')
                wait(lambda: app_state()['text'] == before + '你好x', 'English restored after queued commit')
                clean_keys()

            wait(lambda: window(session['demo_pid']), 'Notes mapped')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            activate(session['demo_pid'])
            wait(lambda: app_state().get('focused')
                 and control.state()['state']['input_method_keyboard_grabbed'], 'initial native focus')

            before = app_state()['text']
            begin_paused()
            queued()
            observed = metrics()['ime_gate']
            time.sleep(.15)  # Deliberate fault duration, not an input-readiness workaround.
            resume(session['demo_pid'])
            finish_pinyin(before)
            record('paused Qt focus handshake preserves exact Chinese text', queued=observed)

            before = app_state()['text']
            defocus()
            pause(session['ime_pid'])
            activate(session['demo_pid'])
            queued()
            observed = metrics()['ime_gate']
            time.sleep(.15)
            resume(session['ime_pid'])
            finish_pinyin(before)
            record('paused Fcitx grab handshake preserves exact Chinese text', queued=observed)

            before = app_state()['text']
            begin_paused()
            previous = counters()['pointer_canceled']
            queued('relocated')
            w = window(session['demo_pid'])
            ev('mousemove', w['x'] + 80, w['y'] + 180, 'click', 1)
            wait(lambda: counters()['pointer_canceled'] == previous + 1, 'same-window click canceled queue')
            resume(session['demo_pid'])
            clean_keys()
            wait(lambda: app_state()['focused'], 'editor active after click')
            ev('key', 'ctrl+End')
            ev('type', '--delay', 20, 'p')
            wait(lambda: app_state()['text'] == before + 'p', 'click canceled old text and accepts fresh text')
            record('pointer press cancels pending input even within the same window')

            # A second independent editable window proves canceled text is not
            # replayed to a new target. Reuse only this owned session's Qt env.
            qt_env = dict(item.split('=', 1) for item in Path(f"/proc/{session['demo_pid']}/environ")
                          .read_text().split('\0') if '=' in item)
            qt_env['LUMA_IME_STATE_LOG'] = str(run / 'other-ime.json')
            with (run / 'other.log').open('wb') as log:
                other = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), 'shell/main.py', '--demo'],
                                         cwd=ROOT, env=qt_env, stdout=log, stderr=log, start_new_session=True)
            owned.add(other.pid)
            wait(lambda: window(other.pid), 'second editor mapped')
            activate(other.pid)
            wait(lambda: app_state(True).get('focused'), 'second editor')
            activate(session['demo_pid'])
            wait(lambda: app_state()['focused'], 'first editor restored')
            before = app_state()['text']
            begin_paused()
            previous = counters()['focus_canceled']
            # Keep Space physically down across cancellation to cover suppression
            # of its later release; Ctrl's already-delivered press must be released.
            ev('keydown', 'ctrl', 'keydown', 'space', 'keyup', 'ctrl')
            ev('type', '--delay', 0, 'discarded')
            wait(lambda: metrics()['ime_gate']['pending_keys'] >= 18, 'held trigger queued')
            activate(other.pid)
            wait(lambda: counters()['focus_canceled'] == previous + 1, 'focus canceled queue')
            ev('keyup', 'space')
            clean_keys()
            ev('type', '--delay', 20, 'fresh')
            wait(lambda: app_state(True)['text'] == 'fresh', 'new editor gets only new text')
            resume(session['demo_pid'])
            time.sleep(.15)
            assert app_state()['text'] == before, app_state()
            record('focus change discards old text and clears held Ctrl/Space', second_text=app_state(True)['text'])

            activate(session['demo_pid'])
            wait(lambda: app_state()['focused'], 'first editor active')
            before = app_state()['text']
            begin_paused()
            previous = counters()['ime_canceled']
            queued('retired')
            os.kill(session['ime_pid'], signal.SIGKILL)
            wait(lambda: counters()['ime_canceled'] == previous + 1, 'IME death canceled queue')
            def replacement():
                updated = json.loads((run / 'session.json').read_text())
                if updated['ime_pid'] != session['ime_pid'] and control.state()['state']['input_method_connected']:
                    return updated
            session = wait(replacement, 'supervised replacement IME', 15)
            owned.add(session['ime_pid'])
            resume(session['demo_pid'])
            wait(lambda: app_state()['focused'] and control.state()['state']['input_method_keyboard_grabbed'], 'replacement grab')
            clean_keys()
            ev('type', '--delay', 20, 'new')
            wait(lambda: app_state()['text'] == before + 'new', 'replacement receives only fresh text')
            record('input method generation change discards pending text', restarts=session['ime_restarts'])

            before = app_state()['text']
            begin_paused()
            previous = counters()['timeout']
            queued('fallback')
            wait(lambda: counters()['timeout'] == previous + 1, 'stalled-client deadline fallback', 3)
            clean_keys()
            observed = metrics()['ime_gate']
            resume(session['demo_pid'])
            wait(lambda: app_state()['text'] == before + 'fallback', 'stalled client receives ordinary fallback text')
            record('client stalled beyond deadline receives ordered ordinary keys on resume', gate=observed)

            # A non-editable Qt widget still binds text-input-v3, but it must
            # receive ordinary shortcuts/text after the bounded IME wait.
            qt_env['LUMA_KEY_SINK_LOG'] = str(run / 'key-sink.json')
            with (run / 'key-sink.log').open('wb') as log:
                sink = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), 'tests/clients/key_sink.py'],
                                        cwd=ROOT, env=qt_env, stdout=log, stderr=log, start_new_session=True)
            owned.add(sink.pid)
            def sink_state():
                path = run / 'key-sink.json'
                return json.loads(path.read_text()) if path.exists() else {}
            wait(lambda: window(sink.pid), 'key sink mapped')
            activate(sink.pid)
            wait(lambda: sink_state().get('focused')
                 and not control.state()['state']['input_method_keyboard_grabbed'], 'non-editable native focus')
            previous = counters()['timeout']
            queued('fallback')
            wait(lambda: counters()['timeout'] == previous + 1, 'bounded wait fallback', 3)
            clean_keys()
            observed = metrics()['ime_gate']
            wait(lambda: sink_state()['text'] == 'fallback' and sink_state()['pressed_count'] == 0,
                 'same-focus timeout preserves ordinary text')
            record('one-second deadline forwards ordinary keys to a non-editable widget', gate=observed)

            previous = counters()['overflow']
            ev('key', '--delay', 0, 'ctrl+space')
            ev('type', '--delay', 0, 'k' * 70)
            wait(lambda: counters()['overflow'] == previous + 1, 'bounded key count fallback')
            clean_keys()
            observed = metrics()['ime_gate']
            assert observed['counters']['max_pending_keys'] == observed['key_limit'] == 128
            wait(lambda: sink_state()['text'] == 'fallback' + 'k' * 70 and sink_state()['pressed_count'] == 0,
                 'overflow preserves all ordinary text')
            record('128-event limit preserves ordering on ordinary-input fallback', gate=observed)
            sink.terminate()
            sink.wait(timeout=5)
            activate(session['demo_pid'])
            wait(lambda: app_state()['focused'], 'Notes active after non-editable receiver')
            before = app_state()['text']

            # Destroy a pending target; the surviving editor must receive none
            # of the canceled presses, including after a return to its focus.
            defocus()
            activate(other.pid)
            wait(lambda: app_state(True)['focused'], 'second editor active')
            ev('mousemove', 1200, 100, 'click', 1)
            wait(lambda: not app_state(True)['focused']
                 and not control.state()['state']['input_method_keyboard_grabbed'], 'second editor defocused')
            pause(other.pid)
            activate(other.pid)
            previous = counters()['focus_canceled']
            queued('destroyed')
            other.kill()
            other.wait(timeout=5)
            paused.discard(other.pid)
            wait(lambda: counters()['focus_canceled'] == previous + 1, 'dead surface canceled queue')
            activate(session['demo_pid'])
            clean_keys()
            ev('type', '--delay', 20, 'alive')
            wait(lambda: app_state()['text'] == before + 'alive', 'surviving editor remains usable')
            record('destroyed target cannot leak queued input into surviving editor')
            result['metrics'] = metrics()
            result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error))
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_metrics'] = control.request('metrics')
                result['failure_text'] = app_state()
            except Exception:
                pass
    finally:
        for pid in paused:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if other and other.poll() is None:
            other.terminate()
            other.wait(timeout=5)
        if sink and sink.poll() is None:
            sink.terminate()
            sink.wait(timeout=5)
        if process.poll() is None:
            os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
        process.communicate(timeout=20)
        if session:
            result['cleanup_details'] = {'runtime_removed': not Path(session['runtime']).exists(),
                                         'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned)}
            result['cleanup'] = all(result['cleanup_details'].values())
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'IME gate verification failed'))


if __name__ == '__main__':
    main()
