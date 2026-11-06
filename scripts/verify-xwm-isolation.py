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

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f"xwm-isolation-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'queued XWM property read with an unresponsive private XWayland; native control responsiveness', 'checks': []}
    sources = [Path(__file__), ROOT/'dependencies/smithay/source.json', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    session = process = None
    try:
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-x11', '--output-dir', str(run)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'session', 40)
        session = json.loads((run/'session.json').read_text()); result['compositor_build'] = session['compositor_build']
        with ControlClient(session['runtime']) as control:
            def windows(): return control.state()['state']['windows']
            w = wait(lambda: next((w for w in windows() if w['title']=='Luma X11 Probe' and w['mapped']), None), 'X11 window')
            core, server = session['compositor_pid'], session['xwayland_pid']
            def stopped(pid): return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0]=='T'
            # Pause only the owned core while the server queues a property notification.
            # This establishes the ordering without racing its normal event dispatch.
            os.kill(core, signal.SIGSTOP); wait(lambda: stopped(core), 'owned core stopped')
            subprocess.run(['xprop', '-id', str(w['x11_id']), '-f', '_NET_WM_NAME', '8u', '-set', '_NET_WM_NAME', 'Queued title'],
                env=dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority']),
                check=True, capture_output=True)
            os.kill(server, signal.SIGSTOP); wait(lambda: stopped(server), 'owned XWayland stopped')
            os.kill(core, signal.SIGCONT)
            # Give the queued event a chance to enter the handler before measuring.
            time.sleep(.1)
            resumed = threading.Event()
            def resume():
                resumed.set(); os.kill(server, signal.SIGCONT)
            timer = threading.Timer(1.2, resume); timer.start()
            try:
                started = time.monotonic(); control.state(); duration = time.monotonic()-started
                check = dict(name='native control responds while XWayland is stopped', seconds=duration,
                    safety_timer_fired=resumed.is_set(), still_stopped=stopped(server))
                check['passed'] = duration<.3 and not check['safety_timer_fired'] and check['still_stopped']
                result['checks'].append(check)
            finally:
                os.kill(server, signal.SIGCONT); timer.cancel(); timer.join()
            wait(lambda: any(w['title']=='Queued title' for w in windows()), 'property applied after server recovery')
            result['checks'].append(dict(name='queued property eventually reaches the model', passed=True))
            result['passed'] = all(c['passed'] for c in result['checks'])
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        if session:
            for key in ['compositor_pid', 'xwayland_pid']:
                try: os.kill(session[key], signal.SIGCONT)
                except ProcessLookupError: pass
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
