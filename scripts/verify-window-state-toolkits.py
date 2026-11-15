#!/usr/bin/env python3
"""Exercise exact Shell state actions on four real application stacks."""
import argparse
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
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    run = ROOT/'.local/verification'/f'window-state-toolkits-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), *sorted((ROOT/'shell').glob('*.py')), ROOT/'shell/Shell.qml', ROOT/'shell/WorkspaceMenu.qml',
               ROOT/'shell/Probe.qml', ROOT/'tests/clients/gtk_probe.py', ROOT/'tests/clients/chromium.html',
               *[ROOT/'scripts'/name for name in ('validation_dock.py', 'validation_remote.py',
                 'verify-remote-input-integration.py', 'control_client.py', 'validation.py', 'capture.py',
                 'run-session.py', 'run-session.sh')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope='Qt/GTK3/Chromium/XWayland real Shell state menu, software rendering',
                  gpu_validation=False, input_mode='RFB' if args.remote_input else 'native XTEST',
                  checks=[], actions=[], observations=[],
                  source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})
    process = session = remote = None
    try:
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-gtk',
            '--with-chromium', '--with-x11', *flags, '--output-dir', str(run)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run/'session.json').exists()

        wait(ready, 'private session startup', 40)
        session = json.loads((run/'session.json').read_text())
        result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
        result['running_core_sha256'] = digest(Path('/proc', str(session['compositor_pid']), 'exe'))
        assert result['running_core_sha256'] == session['compositor_build']['sha256']

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=values))+'\n')
            if remote:
                remote.input(*values)
            else:
                subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                    env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                result['remote_handshake'], result['remote_active'] = remote.handshake, remote.active

            def state():
                return control.state()['state']

            def window(identity):
                return next((w for w in state()['windows'] if w['id']==identity), None)

            titles = {'qt':'Luma Notes', 'gtk':'Luma GTK Probe', 'chromium':'Luma Chromium Probe',
                      'x11':'Luma X11 Probe'}

            def originals():
                windows = state()['windows']
                targets = {kind: next((w for w in windows if w['title']==title and w['mapped']
                    and w['role']=='application' and w['buffer']), None) for kind, title in titles.items()}
                return targets if all(targets.values()) else None

            targets = wait(originals, 'four original application roots')
            result['original_windows'] = targets
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host focus')

            def action(identity, operation='activate', pointer=False):
                reply = activate_window_menu(control, run, identity, ev, operation=operation, pointer=pointer)
                result['actions'].append(reply)
                accepted = ('applied','deferred') if operation=='activate' else (
                    ('applied',) if operation=='minimize' else ('submitted',))
                assert reply['window_action']['action_state'] in accepted, reply

            def rect(w):
                return [w[k] for k in ('x','y','width','height')]

            def layout(identity, maximized, fullscreen, expected):
                def matches():
                    w = window(identity)
                    return (w and w['mapped'] and not w['minimized'] and not w['layout_pending']
                            and w['maximized']==maximized and w['fullscreen']==fullscreen
                            and rect(w)==expected and w)
                committed = wait(matches, f'original {identity} layout {maximized}/{fullscreen}/{expected}')
                result['observations'].append(dict(time_ns=time.monotonic_ns(), window=committed))
                return committed

            def text(kind, identity, scale, value):
                w = wait(lambda: (w if (w:=window(identity)) and w['active'] else None), 'original editor focus')
                if kind in ('qt','chromium'):
                    x, y = w['x']+120, w['y']+(180 if kind=='qt' else 150)
                else:
                    entry = json.loads((run/f'{kind}-geometry.json').read_text())['entry']
                    x = w['x']-w['geometry_offset']['x']+entry[0]+entry[2]/2
                    y = w['y']-w['geometry_offset']['y']+entry[1]+entry[3]/2
                ev('mousemove', round(x*scale), round(y*scale), 'click', 1, 'key', 'ctrl+a')
                ev('type', '--clearmodifiers', value)
                if kind=='qt':
                    wait(lambda: (run/'input.txt').read_text()==value, 'original Qt text')
                elif kind=='chromium':
                    wait(lambda: window(identity)['title']=='Luma Chromium | '+value, 'original Chromium text')
                else:
                    wait(lambda: json.loads((run/f'{kind}-state.json').read_text())['text']==value, 'original GTK/X11 text')

            for scale in (1, 1.5, 2):
                change = (remote.configure_output(1280,800,scale) if remote else
                          control.request('configure_output', width=1280, height=800, scale=scale))
                assert change['status']=='accepted', change
                wait(lambda: state()['outputs'][0]['configuration_id']==change['configuration_id'], 'output configuration')
                wait(lambda: any(w['role']=='shell' and w['buffer'] and w['buffer']['width']==round(w['width']*scale)
                                for w in state()['windows']), 'actual Shell buffer scale')
                output = state()['outputs'][0]
                fill = [output['work_area'][k] for k in ('x','y','width','height')]
                full = [0,0,output['width'],output['height']]
                for kind, original in targets.items():
                    identity = original['id']
                    action(identity)
                    text(kind, identity, scale, f'{kind}-{scale}-floating')
                    floating = rect(window(identity))
                    action(identity, 'maximize', pointer=True)
                    layout(identity, True, False, fill)
                    action(identity, 'fullscreen')
                    layout(identity, True, True, full)
                    action(identity, 'unfullscreen')
                    layout(identity, True, False, fill)
                    action(identity, 'unmaximize', pointer=True)
                    layout(identity, False, False, floating)
                    # Real Escape leaves keyboard Dock focus and returns to the
                    # original app; closing its menu alone does not imply that.
                    ev('key', 'Escape')
                    text(kind, identity, scale, f'{kind}-{scale}-restored')
                    action(identity, 'minimize')
                    wait(lambda: window(identity)['minimized'], 'original target actually minimized')
                    action(identity)
                    restored = layout(identity, False, False, floating)
                    assert restored['pid']==original['pid'] and restored['window_generation']==original['window_generation']
                    text(kind, identity, scale, f'{kind}-{scale}-deiconified')
                    capture(session['display'], session['xauthority'], run/f'{kind}-{scale}x.png', session['host_window'])
                    result['checks'].append(dict(name=f'{kind} fill/fullscreen/restore/minimize and original input',
                                                  scale=scale, passed=True, window=identity, floating=floating))
                    print(f'{kind} {scale}x passed', flush=True)
        result['passed'] = True
    except BaseException as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                result['failure_shell'] = json.loads((run/'shell-state.json').read_text())
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as secondary:
                result['capture_error'] = repr(secondary)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as control:
                    result['remote_terminal'] = remote.close(control)
            except Exception as error:
                result.update(passed=False, remote_cleanup_error=repr(error))
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=20)
            run.mkdir(parents=True, exist_ok=True)
            (run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit'] = process.returncode
        if session:
            result['cleanup'] = process.returncode==0 and not Path(session['runtime']).exists()
            for display in [session['display'], session['xwayland_display']]:
                number = display[1:].split('.')[0]
                result['cleanup'] &= not Path('/tmp/.X11-unix/X'+number).exists() and not Path('/tmp/.X'+number+'-lock').exists()
            result['checks'].append(dict(name='owned runtime/display cleanup', passed=result['cleanup']))
        result['sources_unchanged'] = all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))] for p in sources)
        result['passed'] = result.get('passed',False) and result.get('cleanup',False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
