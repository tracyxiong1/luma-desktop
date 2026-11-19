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
from validation_dock import activate_window, activate_window_menu

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f"xwm-isolation-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'queued XWM metadata, creation and map reads with an unresponsive private XWayland; native input during stall and X11 input after recovery', 'checks': []}
    sources = [Path(__file__), ROOT/'scripts/x11_test_client.py', ROOT/'tests/clients/gtk_probe.py',
        ROOT/'scripts/validation_dock.py', ROOT/'scripts/run-session.py', ROOT/'dependencies/smithay/source.json',
        *sorted((ROOT/'dependencies/smithay').glob('*.patch')), *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    session = process = None
    pidfds = {}
    try:
        mailbox = run/'x11-window-control'
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-x11', '--output-dir', str(run)],
            env=dict(os.environ, LUMA_X11_WINDOW_CONTROL=str(mailbox)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'session', 40)
        session = json.loads((run/'session.json').read_text()); result['compositor_build'] = session['compositor_build']
        mailbox.mkdir(mode=0o700)
        request, response = mailbox/'request.json', mailbox/'response.json'
        sequence = 0

        def raw(operation, **values):
            nonlocal sequence
            sequence += 1
            temporary = request.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(id=sequence, operation=operation, **values)))
            temporary.replace(request)

            def reply():
                if not response.exists():
                    return None
                value = json.loads(response.read_text())
                return value if value['id'] == sequence else None

            value = wait(reply, f'X11 fixture {operation} reply', 3)
            assert 'error' not in value, value
            return value.get('value')

        xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True, timeout=3)
        def record(name, **values):
            result['checks'].append(dict(name=name, passed=True, **values)); print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def windows(): return control.state()['state']['windows']

            def owned_window(identity=None):
                return next((w for w in windows() if w['mapped'] and w['visible'] and w['backend']=='x11'
                             and (w['title']=='Luma X11 Probe' if identity is None else w['x11_id']==identity)
                             and (w['x11_owner'] or {}).get('pid')==session['x11_pid']
                             and w['launch_instance_generation']), None)

            w = wait(owned_window, 'original managed X11 window with XRes proof')
            core, server = session['compositor_pid'], session['xwayland_pid']
            for pid in (core, server):
                pidfds[pid] = os.pidfd_open(pid)

            def send(pid, sig):
                signal.pidfd_send_signal(pidfds[pid], sig)

            def stopped(pid): return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0]=='T'
            def note(): return next((w for w in windows() if w['pid']==session['demo_pid'] and w['mapped']), None)
            wait(note, 'native Notes')
            ev('windowfocus', '--sync', session['host_window'])
            expected = ''
            def isolated(label, queue):
                nonlocal expected
                n = note()
                if not n['active']:
                    activate_window(control, run, n['id'], ev)
                ev('mousemove', n['x']+100, n['y']+180, 'click', 1)
                ev('key', 'ctrl+End')
                # Establish event ordering using only this session's processes.
                resumed = threading.Event()
                def resume():
                    resumed.set()
                    try:
                        send(server, signal.SIGCONT)
                    except ProcessLookupError:
                        pass

                timer = threading.Timer(1.2, resume)
                send(core, signal.SIGSTOP)
                try:
                    wait(lambda: stopped(core), 'owned core stopped', 2)
                    queue()
                    send(server, signal.SIGSTOP)
                    wait(lambda: stopped(server), 'owned XWayland stopped', 2)
                    timer.start()
                    send(core, signal.SIGCONT)
                    time.sleep(.1)  # Give the queued event a chance to enter its handler.
                    started = time.monotonic(); control.state(); duration = time.monotonic()-started
                    check = dict(name=label+' control response', seconds=duration,
                        safety_timer_fired=resumed.is_set(), still_stopped=stopped(server))
                    check['passed'] = duration<.3 and not check['safety_timer_fired'] and check['still_stopped']
                    result['checks'].append(check)
                    assert check['passed'], check
                    started = time.monotonic()
                    ev('type', '--clearmodifiers', 'x'); expected += 'x'
                    try:
                        wait(lambda: (run/'input.txt').exists() and (run/'input.txt').read_text()==expected, 'native input with paused XWayland', .5)
                    except AssertionError:
                        result['native_failure'] = dict(expected=expected, actual=(run/'input.txt').read_text(),
                            ime=json.loads((run/'qt-ime.json').read_text()), windows=windows(),
                            safety_timer_fired=resumed.is_set(), still_stopped=stopped(server))
                        raise
                    duration = time.monotonic()-started
                    assert duration < .5 and not resumed.is_set() and stopped(server)
                    record(label+' real native input while XWayland remains stopped', seconds=duration, text=expected)
                finally:
                    timer.cancel()
                    if timer.ident is not None:
                        timer.join()
                    for pid in (server, core):
                        try:
                            send(pid, signal.SIGCONT)
                        except ProcessLookupError:
                            pass

            def set_title(title):
                subprocess.run(['xprop', '-id', str(w['x11_id']), '-f', '_NET_WM_NAME', '8u', '-set', '_NET_WM_NAME', title],
                    env=xenv, check=True, capture_output=True, timeout=3)

            def title_reached(title):
                return any(row['id']==w['id'] and row['title']==title for row in windows())

            isolated('queued property', lambda: set_title('Queued title'))
            wait(lambda: title_reached('Queued title'), 'property applied to original window after server recovery')
            action = activate_window_menu(control, run, w['id'], ev)
            entry_x, entry_y, entry_width, entry_height = json.loads((run/'x11-geometry.json').read_text())['entry']
            focused = next(row for row in windows() if row['id']==w['id'])
            ev('mousemove', focused['x']+entry_x+entry_width//2, focused['y']+entry_y+entry_height//2, 'click', 1,
               'key', 'a')
            wait(lambda: json.loads((run/'x11-state.json').read_text())['text']=='a', 'recovered GTK receives real keyboard input')
            record('queued property reaches the original window and GTK accepts input after recovery', dock=action)

            def raw_input(identity, label):
                current = wait(lambda: owned_window(identity), 'mapped X11 surface with actual XRes proof')
                assert current['launch_instance_generation']==w['launch_instance_generation']
                assert current['x11_owner']['binding']!=w['x11_owner']['binding']
                action = activate_window_menu(control, run, current['id'], ev)
                raw('keys', window=identity, character='a')
                ev('key', 'a')
                keys = wait(lambda: raw('keys', window=identity, character='a'), 'real X11 keyboard input to exact window')
                assert keys==1, keys
                raw('destroy', window=identity)
                wait(lambda: not any(row['id']==current['id'] for row in windows()), 'original X11 surface destroyed')
                record(label, x11_id=identity, x11_owner=current['x11_owner'], dock=action, keys=keys)

            created = None
            def create():
                nonlocal created
                created = raw('create', title='Created during pause')
                raw('map', window=created)

            isolated('queued creation', create)
            raw_input(created, 'created window maps and accepts real X11 input after recovery')

            existing = raw('create', title='Mapped during pause')
            def selected_by_wm():
                value = subprocess.check_output(['xwininfo', '-id', str(existing), '-events'], env=xenv, text=True, timeout=3)
                return 'PropertyChange' in value
            wait(selected_by_wm, 'XWM has processed creation of unmapped window')
            # Subscription happens in the reader before the CreateNotify reaches
            # the main loop. Observe a later event there as an explicit barrier.
            set_title('Creation barrier')
            wait(lambda: title_reached('Creation barrier'), 'main loop applied events after creation')
            assert not any(row['x11_id']==existing and row['mapped'] for row in windows())
            isolated('queued first map', lambda: raw('map', window=existing))
            raw_input(existing, 'previously created window maps and accepts real input after queued MapRequest recovery')
            result['passed'] = all(c['passed'] for c in result['checks'])
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        for fd in pidfds.values():
            try: signal.pidfd_send_signal(fd, signal.SIGCONT)
            except ProcessLookupError: pass
            finally: os.close(fd)
        if process:
            if process.poll() is None:
                if session:
                    os.kill(session['session_pid'], signal.SIGTERM)
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            process.communicate(timeout=30)
        if session:
            pids = [v for k, v in session.items() if k.endswith('_pid') and isinstance(v, int)]
            result['cleanup'] = not Path(session['runtime']).exists() and all(not Path('/proc', str(pid)).exists() for pid in pids)
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n'); print(run, flush=True)
    if not result.get('passed'): raise SystemExit(result.get('error', 'XWM isolation validation failed'))


if __name__=='__main__': main()
