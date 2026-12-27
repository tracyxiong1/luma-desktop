#!/usr/bin/env python3
"""Pause the owned IME to expose retiring grabs during GTK focus/reset."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import verifier_session_env, wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f"ime-transition-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'GTK3/Fcitx retiring grab, real XTest input, isolated software output', 'checks': []}
    product, bundle = ROOT, None
    launcher = [str(ROOT / 'scripts/run-session.sh')]
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = ['/usr/bin/python3', '-B', str(ROOT / 'scripts/releasectl.py'),
                    '--store', str(releases.store), 'launch', '--bundle', name, '--']
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
    session = None
    paused = False
    process = subprocess.Popen([*launcher, '--with-demo', '--with-gtk',
        '--with-ime', '--max-output-size', '3200x2400', '--output-dir', str(run)], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, env=verifier_session_env(dict(os.environ, LUMA_GTK_SECOND_ENTRY='1')))
    try:
        wait(lambda: (run / 'session.json').exists(), 'session startup', 40)
        session = json.loads((run / 'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        result['gtk3_runtime'] = session.get('gtk3_runtime')
        if bundle:
            executable = Path(f"/proc/{session['compositor_pid']}/exe").resolve(strict=True)
            assert executable == product / 'target' / bundle['profile'] / 'luma-compositor'
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ,
                DISPLAY=session['display'], XAUTHORITY=session['xauthority']), capture_output=True, check=True)
        def gtk():
            return json.loads((run / 'gtk-state.json').read_text())
        def note():
            p = run / 'input.txt'
            return p.read_text() if p.exists() else ''
        def pause():
            nonlocal paused
            os.kill(session['ime_pid'], signal.SIGSTOP); paused = True
            wait(lambda: '\nState:\tT' in Path(f"/proc/{session['ime_pid']}/status").read_text(), 'owned Fcitx stopped')
        def resume():
            nonlocal paused
            os.kill(session['ime_pid'], signal.SIGCONT); paused = False
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details)); print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def state():
                return control.state()['state']
            def metrics():
                return control.request('metrics')
            def gate():
                return metrics()['ime_gate']
            def window(kind):
                pid = session['gtk_pid' if kind == 'gtk' else 'demo_pid']
                return next((w for w in state()['windows'] if w['pid'] == pid and w['buffer']), None)
            def activate(kind):
                activate_window(control, run, window(kind)['id'], ev)
            def clean():
                def check():
                    m = metrics()
                    return m['ime_gate']['pending_keys'] == m['ime_gate']['suppressed_keys'] == m['keyboard_pressed_count'] == 0
                wait(check, 'no held, suppressed or queued keys')
            def ready_after(generation):
                wait(lambda: (g := gate())['grab_generation'] == g['required_grab_generation'] > generation
                     and state()['input_method_keyboard_grabbed'], 'new input-method grab')
            def click_entry(scale=1, name='entry'):
                w = window('gtk'); box = json.loads((run / 'gtk-geometry.json').read_text())[name]
                ev('mousemove', round((w['x'] - w['geometry_offset']['x'] + box[0] + 20) * scale),
                   round((w['y'] - w['geometry_offset']['y'] + box[1] + box[3] / 2) * scale), 'click', 1)
                if name == 'entry':
                    ev('key', '--delay', 0, 'End')
            def to_note():
                previous = gate()['grab_generation']; activate('note'); ready_after(previous)
            wait(lambda: window('gtk') and window('note') and (run / 'gtk-geometry.json').exists(), 'clients mapped')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            previous = gate()['grab_generation']; activate('gtk'); click_entry(); ready_after(previous)
            ev('type', '--delay', 0, '--', 'seed')
            wait(lambda: gtk()['text'] == 'seed', 'initial text')
            expected = 'seed'
            for scale in (1, 2):
                response = control.request('configure_output', width=1280, height=800, scale=scale)
                assert response['status'] == 'accepted', response
                wait(lambda: state()['outputs'][0]['configuration_id'] == response['configuration_id'], 'output applied')
                wait(lambda: window('gtk')['buffer']['scale'] == scale, 'native GTK buffer scale')
                for index in range(6):
                    to_note(); pause(); activate('gtk'); click_entry(scale)
                    text = f'-focus{scale}{index}'
                    ev('type', '--delay', 0, '--', text)
                    wait(lambda: gate()['pending_keys'] >= len(text) * 2, 'ordinary keys retained during old grab')
                    assert gtk()['text'] == expected
                    resume(); expected += text
                    wait(lambda: gtk()['text'] == expected, 'exact text after focus transition')
                    clean()
                record('paused IME across GTK focus retains every ordinary key', scale=scale, cycles=6)
                pause(); click_entry(scale, 'second_entry'); click_entry(scale)
                wait(lambda: gate()['required_grab_generation'] > gate()['grab_generation'], 'same-focus GTK enable committed')
                text = f'-reset{scale}'
                ev('type', '--delay', 0, '--', text)
                wait(lambda: gate()['pending_keys'] >= len(text) * 2, 'same-focus keys queued')
                assert gtk()['text'] == expected and gtk()['second_text'] == ''
                resume(); expected += text
                wait(lambda: gtk()['text'] == expected, 'exact text after same-focus reset')
                clean(); record('GTK same-focus enable waits for its replacement grab', scale=scale)

            to_note(); pause(); activate('gtk'); click_entry(2)
            ev('key', '--delay', 0, 'ctrl+space')
            ev('type', '--delay', 0, '--', 'nihao')
            wait(lambda: gate()['pending_keys'] >= 14, 'Ctrl and IME trigger retained together')
            resume()
            wait(lambda: gtk()['preedit'].replace(' ', '') == 'nihao', 'complete GTK preedit after queued trigger')
            ev('key', 'space'); expected += '你好'
            wait(lambda: gtk()['text'] == expected and not gtk()['preedit'], 'exact GTK Chinese commit')
            ev('key', 'ctrl+space'); ev('type', '--delay', 0, '--', 'x'); expected += 'x'
            wait(lambda: gtk()['text'] == expected, 'English restored after queued trigger')
            clean(); record('queued Ctrl+Space preserves complete GTK Chinese input and English restoration')

            to_note(); pause(); activate('gtk'); click_entry(2)
            before_timeout = gate()['counters']['timeout']
            ev('type', '--delay', 0, '--', '-timeout')
            wait(lambda: gate()['counters']['timeout'] == before_timeout + 1, 'bounded timeout', 3)
            expected += '-timeout'
            wait(lambda: gtk()['text'] == expected, 'fallback bypasses retired IME while stopped')
            clean(); resume()
            wait(lambda: gate()['grab_generation'] == gate()['required_grab_generation'], 'IME caught up')
            ev('type', '--delay', 0, '--', '-after')
            expected += '-after'
            wait(lambda: gtk()['text'] == expected, 'no replay after timeout')
            clean(); record('one-second fallback bypasses stale grab without duplicate replay')

            to_note(); pause(); activate('gtk'); click_entry(2)
            previous = gate()['counters']['focus_canceled']; before_note = note()
            ev('type', '--delay', 0, '--', 'discard')
            wait(lambda: gate()['pending_keys'] >= 14, 'cancellation keys queued')
            activate('note')
            wait(lambda: gate()['counters']['focus_canceled'] == previous + 1, 'old-focus queue canceled')
            resume()
            wait(lambda: gate()['grab_generation'] == gate()['required_grab_generation'], 'replacement focus ready')
            clean()
            ev('type', '--delay', 0, '--', 'fresh')
            wait(lambda: note() == before_note + 'fresh', 'new focus receives only fresh input')
            assert gtk()['text'] == expected
            clean(); record('focus cancellation prevents queued text leaking to another application')
            result['metrics'] = metrics(); result['gtk_text'] = gtk()['text']
            result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']; result['failure_metrics'] = control.request('metrics')
                result['failure_gtk'] = json.loads((run / 'gtk-state.json').read_text())
            except Exception as snapshot_error:
                result['snapshot_error'] = str(snapshot_error)
    finally:
        if paused:
            os.kill(session['ime_pid'], signal.SIGCONT)
        if process.poll() is None:
            os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
        process.communicate(timeout=20)
        if session:
            result['cleanup'] = not Path(session['runtime']).exists() and not (run / 'remote-url').exists() and all(
                not Path(f'/proc/{pid}').exists() for pid in [session['session_pid'],session['compositor_pid'],
                session['gtk_pid'],session['demo_pid'],session['shell_pid'],session['ime_pid'],*session['remote_pids']])
            result['passed'] = result.get('passed',False) and result['cleanup']
        if bundle:
            result['installed_bundle']['sealed_after_run'] = releases.validate(name) == (product, bundle)
            result['passed'] = result.get('passed', False) and result['installed_bundle']['sealed_after_run']
        files = [*sorted((product / 'crates/luma-compositor/src').rglob('*.rs')),
                 product / 'tests/clients/gtk_probe.py']
        result['source_sha256'] = {str(p.relative_to(product)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        result['source_sha256'][str(Path(__file__).relative_to(ROOT))] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        run.mkdir(parents=True,exist_ok=True); (run / 'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(run,flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error','transition cleanup failed'))


if __name__ == '__main__':
    main()
