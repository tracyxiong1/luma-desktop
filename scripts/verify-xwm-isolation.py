#!/usr/bin/env python3
"""A queued XWM property read must not block native clients when XWayland stalls."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import traceback

from control_client import ControlClient
from validation import wait
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f"xwm-isolation-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'queued XWM metadata, creation and map reads with an unresponsive private XWayland; real native input', 'checks': []}
    sources = [Path(__file__), ROOT/'scripts/x11_test_client.py', ROOT/'dependencies/smithay/source.json',
        *sorted((ROOT/'dependencies/smithay').glob('*.patch')), *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    session = process = raw = None
    try:
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-x11', '--output-dir', str(run)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'session', 40)
        session = json.loads((run/'session.json').read_text()); result['compositor_build'] = session['compositor_build']
        xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name, **values):
            result['checks'].append(dict(name=name, passed=True, **values)); print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def windows(): return control.state()['state']['windows']
            w = wait(lambda: next((w for w in windows() if w['title']=='Luma X11 Probe' and w['mapped']), None), 'X11 window')
            core, server = session['compositor_pid'], session['xwayland_pid']
            def stopped(pid): return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0]=='T'
            def note(): return next((w for w in windows() if w['title']=='Luma Notes' and w['mapped']), None)
            wait(note, 'native Notes')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            expected = ''
            def isolated(label, queue):
                nonlocal expected
                n = note(); control.request('activate', window=n['id'])
                ev('mousemove', n['x']+100, n['y']+180, 'click', 1)
                ev('key', 'ctrl+End')
                # Establish event ordering using only this session's processes.
                os.kill(core, signal.SIGSTOP); wait(lambda: stopped(core), 'owned core stopped')
                queue()
                os.kill(server, signal.SIGSTOP); wait(lambda: stopped(server), 'owned XWayland stopped')
                os.kill(core, signal.SIGCONT)
                time.sleep(.1)  # Give the queued event a chance to enter its handler.
                resumed = threading.Event()
                def resume():
                    resumed.set(); os.kill(server, signal.SIGCONT)
                timer = threading.Timer(1.2, resume); timer.start()
                try:
                    started = time.monotonic(); control.state(); duration = time.monotonic()-started
                    check = dict(name=label+' control response', seconds=duration,
                        safety_timer_fired=resumed.is_set(), still_stopped=stopped(server))
                    check['passed'] = duration<.3 and not check['safety_timer_fired'] and check['still_stopped']
                    result['checks'].append(check)
                    assert check['passed'], check
                    ev('type', '--clearmodifiers', 'x'); expected += 'x'
                    try:
                        wait(lambda: (run/'input.txt').exists() and (run/'input.txt').read_text()==expected, 'native input with paused XWayland', .5)
                    except AssertionError:
                        result['native_failure'] = dict(expected=expected, actual=(run/'input.txt').read_text(),
                            ime=json.loads((run/'qt-ime.json').read_text()), windows=windows(),
                            safety_timer_fired=resumed.is_set(), still_stopped=stopped(server))
                        raise
                    assert not resumed.is_set() and stopped(server)
                    record(label+' real native input while XWayland remains stopped')
                finally:
                    os.kill(server, signal.SIGCONT); timer.cancel(); timer.join()
            def property_change():
                subprocess.run(['xprop', '-id', str(w['x11_id']), '-f', '_NET_WM_NAME', '8u', '-set', '_NET_WM_NAME', 'Queued title'],
                    env=xenv, check=True, capture_output=True)
            isolated('queued property', property_change)
            wait(lambda: any(w['title']=='Queued title' for w in windows()), 'property applied after server recovery')
            record('queued property reaches the model after server recovery')

            raw = X11Windows(session['xwayland_display'], session['xwayland_authority'])
            created = []
            def create():
                identity = raw.create('Created during pause'); created.append(identity); raw.map(identity)
            isolated('queued creation', create)
            def raw_window(identity): return next((w for w in windows() if w['x11_id']==identity and w['mapped']), None)
            def raw_input(identity):
                current = wait(lambda: raw_window(identity), 'raw X11 surface after recovery')
                control.request('activate', window=current['id']); wait(lambda: raw_window(identity)['active'], 'raw X11 focus')
                raw.keys(); ev('key', 'a'); wait(lambda: raw.keys()>0, 'real X11 keyboard input')
            raw_input(created[0]); raw.destroy(created[0]); wait(lambda: not raw_window(created[0]), 'raw surface destroyed')
            record('created window maps and accepts real X11 input after recovery')

            existing = raw.create('Mapped during pause')
            def selected_by_wm():
                value = subprocess.check_output(['xwininfo', '-id', str(existing), '-events'], env=xenv, text=True)
                return 'PropertyChange' in value
            wait(selected_by_wm, 'XWM has processed creation of unmapped window')
            # Subscription happens in the reader before the CreateNotify reaches
            # the main loop. Observe a later event there as an explicit barrier.
            subprocess.run(['xprop', '-id', str(w['x11_id']), '-f', '_NET_WM_NAME', '8u',
                '-set', '_NET_WM_NAME', 'Creation barrier'], env=xenv, check=True, capture_output=True)
            wait(lambda: any(w['title']=='Creation barrier' for w in windows()), 'main loop applied events after creation')
            isolated('queued first map', lambda: raw.map(existing))
            raw_input(existing); raw.destroy(existing); wait(lambda: not raw_window(existing), 'mapped fixture destroyed')
            record('previously created window maps and accepts real input after queued MapRequest recovery')
            result['passed'] = all(c['passed'] for c in result['checks'])
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        if session:
            for key in ['compositor_pid', 'xwayland_pid']:
                try: os.kill(session[key], signal.SIGCONT)
                except ProcessLookupError: pass
        if raw: raw.close()
        if process:
            if process.poll() is None: os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=30)
        if session:
            pids = [v for k, v in session.items() if k.endswith('_pid') and isinstance(v, int)]
            result['cleanup'] = not Path(session['runtime']).exists() and all(not Path('/proc', str(pid)).exists() for pid in pids)
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n'); print(run, flush=True)
    if not result.get('passed'): raise SystemExit(result.get('error', 'XWM isolation validation failed'))


if __name__=='__main__': main()
