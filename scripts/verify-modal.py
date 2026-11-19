#!/usr/bin/env python3
"""Exercise native Qt modal relations through real Wayland and XTest input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true', help='drive the same modal matrix through an actual authenticated RFB lease')
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f"modal-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'Qt 6.11.3 xdg-dialog parent-scoped modality; software winit',
              'gpu_validation': False, 'input_mode': 'RFB' if args.remote_input else 'native XTEST', 'checks': []}
    sources = [*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')), Path(__file__),
               ROOT/'tests/clients/modal_probe.py', ROOT/'scripts/validation_dock.py',
               ROOT/'scripts/validation_remote.py', ROOT/'scripts/verify-remote-input-integration.py',
               ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py', ROOT/'scripts/qt_runtime.py',
               ROOT/'scripts/run-session.py', ROOT/'scripts/run-session.sh',
               ROOT/'shell/Shell.qml', *sorted((ROOT/'shell').glob('*.py'))]
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    process = fixture = session = remote = None
    try:
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size','3200x2400']
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', *flags,
                                    '--output-dir', str(run)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session startup', 40)
        session = json.loads((run / 'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        result['running_core_sha256'] = hashlib.sha256(Path('/proc', str(session['compositor_pid']), 'exe').read_bytes()).hexdigest()
        assert result['running_core_sha256'] == session['compositor_build']['sha256']
        environment, result['qt_build'] = prepare(dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_WAYLAND_DISABLE_WINDOWDECORATION='1', QT_IM_MODULE='none',
            LUMA_MODAL_LOG=str(run / 'modal.json')), 'luma')
        with (run / 'fixture.log').open('wb') as log:
            fixture = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), str(ROOT / 'tests/clients/modal_probe.py')],
                env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        input_env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
        def ev(*args):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=args))+'\n')
            if remote:
                remote.input(*args)
            else:
                subprocess.run(['xdotool', *map(str, args)], env=input_env, check=True, capture_output=True)
        def client():
            path = run / 'modal.json'
            return json.loads(path.read_text()) if path.exists() else {'sequence': 0, 'windows': {}}
        sequence = 0
        def command(op, **values):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((json.dumps(dict(op=op, sequence=sequence, **values)) + '\n').encode())
            fixture.stdin.flush()
            wait(lambda: client()['sequence'] == sequence, 'fixture command ' + op)
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details))
            print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                result['remote_handshake'], result['remote_active'] = remote.handshake, remote.active
            def windows():
                return control.state()['state']['windows']
            def window(name):
                return next((w for w in windows() if w['title'] == 'Luma Modal ' + name
                             and w['buffer'] and w['buffer']['width']), None)
            def active(name):
                return (w := window(name)) and w['active']
            def activate(name, target=None):
                action = activate_window_menu(control, run, window(name)['id'], ev,
                    expected_window_id=window(target or name)['id'])
                result.setdefault('window_menu_input', []).append(action)
                wait(lambda: active(target or name), 'activate ' + (target or name))
            def widget(name, kind, scale=1, click=True):
                w = window(name)
                box = client()['windows'][name]['widgets'][kind]
                # Pick an uncovered point near the left edge of the wide parent widgets.
                x = w['x'] - w['geometry_offset']['x'] + box[0] + min(12, box[2] // 2)
                y = w['y'] - w['geometry_offset']['y'] + box[1] + box[3] // 2
                ev('mousemove', round(x * scale), round(y * scale))
                if click:
                    ev('click', 1)
            def text(name, expected):
                wait(lambda: client()['windows'][name]['text'] == expected, 'text in ' + name)
            def create(name, parent=None, modal=False, size=None):
                command('create', name=name, parent=parent, modal=modal, size=size or [320, 180])
                return wait(lambda: window(name), 'mapped ' + name)
            def destroy(name):
                command('destroy', name=name)
                wait(lambda: not window(name), 'destroyed ' + name)

            wait(lambda: window('parent'), 'parent mapped')
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
            original_parent = window('parent')
            command('minimize', name='parent')
            wait(lambda: window('parent')['minimized'] and not window('parent')['active'], 'Qt Widgets minimize request')
            activate('parent')
            assert window('parent')['id'] == original_parent['id'] and window('parent')['visible']
            record('Qt Widgets client minimize request restores the same mapped window')
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
            activate('parent')
            geometry = ('x', 'y', 'width', 'height')
            floating = [window('parent')[k] for k in geometry]
            output, = control.state()['state']['outputs']
            for mode_name, flag, frame in [('maximize', 'maximized', output['work_area']),
                                           ('fullscreen', 'fullscreen', output)]:
                expected = [frame[k] for k in geometry]
                command('layout', name='parent', mode=mode_name)
                wait(lambda: window('parent')[flag] and not window('parent')['layout_pending'] and
                     [window('parent')[k] for k in geometry] == expected, 'Qt ' + mode_name)
                widget('parent','entry'); ev('type','--clearmodifiers',mode_name);text('parent',mode_name)
                ev('key','ctrl+a','BackSpace');text('parent','')
                command('layout', name='parent', mode='normal')
                wait(lambda: not window('parent')['maximized'] and not window('parent')['fullscreen'] and
                     not window('parent')['layout_pending'] and [window('parent')[k] for k in geometry] == floating,
                     'Qt returns to floating geometry')
            record('Qt Widgets real fill/fullscreen requests resize, receive input and restore the exact floating rectangle')
            dialog = create('dialog', 'parent', True)
            wait(lambda: active('dialog'), 'initial modal focus')
            assert dialog['parent'] == window('parent')['id'] and dialog['modal_hint']
            activate('parent', 'dialog')
            assert window('parent')['blocked_by'] == dialog['id']
            ev('type', '--clearmodifiers', 'first')
            text('dialog', 'first')
            record('parent activation resolves to mapped modal and real keyboard input reaches it')

            widget('parent', 'button')
            ev('type', '--clearmodifiers', 'second')
            text('dialog', 'firstsecond')
            assert active('dialog') and client()['windows']['parent']['clicks'] == 0
            assert client()['windows']['dialog']['clicks'] == 0
            capture(session['display'], session['xauthority'], run / 'parent-blocked.png', session['host_window'])
            record('blocked parent pointer press does not click through or steal keyboard focus')

            other = create('other', size=[420, 260])
            activate('other')
            widget('other', 'entry')
            ev('type', '--clearmodifiers', 'independent')
            text('other', 'independent')
            assert window('other')['blocked_by'] is None and other['parent'] is None
            activate('parent', 'dialog')
            record('independent window in the same application remains usable')

            create('nested', 'dialog', True, [230, 140])
            activate('parent', 'nested')
            assert window('dialog')['blocked_by'] == window('nested')['id']
            assert window('parent')['blocked_by'] == window('nested')['id']
            ev('type', '--clearmodifiers', 'nested')
            text('nested', 'nested')
            destroy('nested')
            wait(lambda: active('dialog'), 'nested close returns focus')
            destroy('dialog')
            wait(lambda: active('parent'), 'modal close returns parent')
            widget('parent', 'button')
            wait(lambda: client()['windows']['parent']['clicks'] == 1, 'parent pointer restored')
            record('nested modal chain resolves to deepest target and closes back through parents')

            create('tool', 'parent', False)
            assert not window('tool')['modal_hint'] and window('parent')['blocked_by'] is None
            activate('parent')
            widget('parent', 'entry')
            ev('type', '--clearmodifiers', 'nonmodal')
            text('parent', 'nonmodal')
            destroy('tool')
            assert active('parent')
            record('non-modal transient does not block its parent or change focus when destroyed')

            activate('other')
            create('background', 'parent', True)
            assert active('other')
            ordered = [w['id'] for w in windows()]
            assert ordered.index(window('background')['id']) < ordered.index(window('other')['id'])
            activate('parent', 'background')
            destroy('background')
            wait(lambda: active('parent'), 'background modal closes')
            record('background modal preserves foreground focus and stacking until explicit activation')

            create('hidden', 'parent', True)
            command('hide', name='hidden')
            wait(lambda: not window('hidden'), 'hidden dialog unmapped')
            activate('parent')
            assert window('parent')['blocked_by'] is None
            command('show', name='hidden')
            wait(lambda: window('hidden'), 'hidden dialog remapped')
            activate('parent', 'hidden')
            destroy('hidden')
            wait(lambda: active('parent'), 'remapped dialog closes')
            record('hidden modal stops blocking and remapped modal restores the relation')

            for scale in (1.5, 2):
                configuration = remote.configure_output(1280,800,scale) if remote else control.request('configure_output', width=1280, height=800, scale=scale)
                assert configuration['status'] == 'accepted'
                wait(lambda: control.state()['state']['outputs'][0]['configuration_id'] == configuration['configuration_id'], 'output scale')
                activate('parent')
                create('scaled', 'parent', True)
                wait(lambda: window('scaled')['buffer']['width'] == round(window('scaled')['width'] * scale), 'scaled client buffer')
                activate('parent', 'scaled')
                clicks = client()['windows']['parent']['clicks']
                widget('parent', 'button', scale)
                assert active('scaled')
                widget('scaled', 'entry', scale)
                ev('type', '--clearmodifiers', 'scaled')
                text('scaled', 'scaled')
                assert client()['windows']['parent']['clicks'] == clicks
                # Only settle the illustrative capture; input was asserted above.
                time.sleep(.25)
                capture(session['display'], session['xauthority'], run / f'modal-{scale}x.png', session['host_window'])
                destroy('scaled')
                wait(lambda: active('parent'), 'scaled dialog closes')
                record('scaled modal hit testing, native buffer and focus restoration', scale=scale)

            create('crash', 'parent', True)
            wait(lambda: active('crash'), 'modal before crash')
            fixture.kill()
            fixture.wait(timeout=5)
            wait(lambda: not any(w['pid'] == fixture.pid for w in windows()), 'crashed client windows removed')
            note = wait(lambda: next((w for w in windows() if w['title'] == 'Luma Notes'), None), 'surviving app')
            result.setdefault('window_menu_input', []).append(activate_window_menu(control, run, note['id'], ev))
            ev('mousemove', (note['x'] + 100) * 2, (note['y'] + 180) * 2, 'click', 1)
            ev('type', '--clearmodifiers', 'survived')
            wait(lambda: (run / 'input.txt').read_text() == 'survived', 'surviving app input')
            record('modal client crash removes its relations and another application accepts real input')
            result['final_windows'] = windows()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as observer:
                    (run / 'failure-core.json').write_text(json.dumps(observer.state(), indent=2) + '\n')
                    (run / 'failure-metrics.json').write_text(json.dumps(observer.request('metrics'), indent=2) + '\n')
                (run / 'failure-shell.json').write_bytes((run / 'shell-state.json').read_bytes())
                capture(session['display'], session['xauthority'], run / 'failure.png', session['host_window'])
            except Exception as observation_error:
                result['failure_observation_error'] = repr(observation_error)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as cleanup_control:
                    result['remote_terminal'] = remote.close(cleanup_control)
            except Exception as error:
                result.update(passed=False, remote_cleanup_error=str(error))
        if fixture and fixture.poll() is None:
            fixture.terminate()
            fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
            result['supervisor_exit'] = process.returncode
        if session:
            owned = [session['session_pid'], session['compositor_pid'], session['shell_pid'],
                     session['demo_pid'], *session['remote_pids'], *([fixture.pid] if fixture else [])]
            port_closed = None
            if session['remote']:
                with socket.socket() as probe:
                    port_closed = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            result['remote_port_closed'] = port_closed
            result['cleanup'] = (not Path(session['runtime']).exists() and not (run / 'remote-url').exists()
                                 and port_closed is not False and all(not Path(f'/proc/{pid}').exists() for pid in owned))
            result['passed'] = result.get('passed', False) and result['cleanup']
        result['sources_unchanged'] = all(hashlib.sha256(p.read_bytes()).hexdigest()==result['source_sha256'][str(p.relative_to(ROOT))]
                                          for p in sources)
        result['passed'] = result.get('passed', False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'modal validation or cleanup failed'))


if __name__ == '__main__':
    main()
