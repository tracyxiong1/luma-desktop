#!/usr/bin/env python3
"""Withdraw exact window-state targets while real input remains held."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import time
import traceback

from capture import capture
from application_model import install_fixture_entry
from control_client import ControlClient
from qt_runtime import PREFIX_ENV, prepare
from validation import path_identity, pin_paths, wait, x11_display_paths
from validation_dock import activate_window_menu, hover_window_control, open_window_menu, window_control_point
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]


def pointer_evidence(control):
    metrics = control.request('metrics')
    return {key: metrics.get(key) for key in ('pointer_window', 'pointer_buttons_pressed',
                                             'pointer_grabbed', 'shell_popup_geometry')}


def hover_launcher(control, run, send, evidence):
    """Recheck the presented Dock after host focus and each pointer move."""
    previous = None

    def hovered():
        nonlocal previous
        shown = presented_shell(control, run)
        if not shown:
            previous = None
            return False
        _, panels, shell, _ = shown
        dock, ui = panels['dock'], shell['switcher_ui']
        button = ui.get('buttons', {}).get('launcher')
        if (not button or not button['visible'] or not button['enabled'] or ui['active']
                or dock.get('layout_pending')
                or (ui['dock_width'], ui['dock_height']) != (dock['width'], dock['height'])):
            previous = None
            return False
        scale = shell['state']['outputs'][0]['scale']
        point = tuple(round((dock[k] - dock['geometry_offset'][k] + button[k] + button[size] / 2) * scale)
                      for k, size in (('x', 'width'), ('y', 'height')))
        target = (dock['id'], dock['x'], dock['y'], button, point)
        evidence.update(window=dock['id'], dock_x=dock['x'], dock_y=dock['y'],
                        launcher=button, point=point, hovered=ui['launcher_hovered'])
        if previous != target:
            previous = target
            send('mousemove', *point)
            return False
        return ui['launcher_hovered'] and control.request('metrics')['pointer_window'] == dock['id']

    wait(hovered, 'the pointer enters the Launcher on the settled Dock')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true', help='drive the same modal matrix through an actual authenticated RFB lease')
    parser.add_argument('--repeat-mixed-2x', type=int, default=0,
                        help='repeat the 2x held-pointer and keyboard selection case')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not 0 <= args.repeat_mixed_2x <= 30:
        parser.error('--repeat-mixed-2x must be in 0..30')
    run = ROOT / '.local/verification' / f"window-state-withdrawal-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'Real held Shell state buttons, target withdrawal/replacement and mixed input; software output',
              'gpu_validation': False, 'input_mode': 'RFB' if args.remote_input else 'native XTEST', 'checks': []}
    sources = [*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')), Path(__file__),
               ROOT/'tests/clients/modal_probe.py', ROOT/'scripts/validation_dock.py',
               ROOT/'scripts/validation_remote.py', ROOT/'scripts/verify-remote-input-integration.py',
               ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py', ROOT/'scripts/qt_runtime.py', ROOT/'scripts/capture.py', ROOT/'tests/clients/qt_bootstrap.py',
               ROOT/'scripts/run-session.py', ROOT/'scripts/run-session.sh',
               ROOT/'scripts/validation_shell_supervision.py',
               ROOT/'scripts/application_model.py', ROOT/'scripts/desktop_catalog.py',
               ROOT/'shell/Shell.qml', *sorted((ROOT/'shell').glob('*.py'))]
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    reference_paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original_refs = [path_identity(path) for path in reference_paths]
    process = session = remote = fixture_pid = None
    display_pins = ExitStack()
    display_paths = {}
    display_server_pid = None
    try:
        product, bundle = ROOT, None
        launch = [str(ROOT/'scripts/run-session.sh')]
        if args.installed_bundle:
            from releasectl import Releases

            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launch = ['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                      'launch', '--bundle', name, '--']
            result['installed_bundle'] = {field: bundle[field] for field in ('name', 'commit', 'profile')}
            result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size','3200x2400']
        process = subprocess.Popen([*launch, '--with-demo', *flags, '--output-dir', str(run)],
                                   cwd=product, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session startup', 40)
        session = json.loads((run / 'session.json').read_text())
        for display in (session['display'], session.get('xwayland_display')):
            if display:
                display_paths.update(display_pins.enter_context(pin_paths(x11_display_paths(display))))
        backend = json.loads((run/'backend-display.json').read_text())
        assert all(display_paths[Path(path)] == identity for path, identity in backend['files'].items())
        display_server_pid = backend['server_pid']
        result['compositor_build'] = session['compositor_build']
        image = Path('/proc', str(session['compositor_pid']), 'exe')
        result['running_core_sha256'] = hashlib.sha256(image.read_bytes()).hexdigest()
        assert result['running_core_sha256'] == session['compositor_build']['sha256']
        environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_WAYLAND_DISABLE_WINDOWDECORATION='1', QT_IM_MODULE='none',
            LUMA_MODAL_LOG=str(run / 'modal.json'))
        if bundle:
            assert image.resolve(strict=True) == product/'target'/bundle['profile']/'luma-compositor'
            environment[PREFIX_ENV] = str(product/'.local/qt-wayland')
        # The archived verifier knows this release's build inputs and ABI.
        prepare_qt = runpy.run_path(str(product/'scripts/qt_runtime.py'))['prepare'] if bundle else prepare
        environment, result['qt_build'] = prepare_qt(environment, 'luma')
        assert result['qt_build']['build_manifest_sha256'] == session['qt_build']['build_manifest_sha256']
        command_dir=run/'fixture-commands';command_dir.mkdir()
        fixture_id = 'org.luma.ModalProbe.desktop'
        pin_keys=('LD_LIBRARY_PATH','LUMA_QT_GUI_LIBRARY','LUMA_QT_GUI_LIBRARY_SHA256',
            'LUMA_QT_XDG_SHELL_PLUGIN','LUMA_QT_XDG_SHELL_PLUGIN_SHA256','QT_QPA_PLATFORM',
            'QT_WAYLAND_DISABLE_WINDOWDECORATION','QT_IM_MODULE','LUMA_MODAL_LOG')
        fixture_argv=['/usr/bin/env',*[key+'='+environment[key]for key in pin_keys if key in environment],
            'LUMA_MODAL_COMMAND_DIR='+str(command_dir),str(ROOT/'.local/venv/bin/python'),str(ROOT/'tests/clients/modal_probe.py')]
        install_fixture_entry(run/'data',fixture_id,'Window State Probe',fixture_argv,
            app_ids=['org.luma.ModalProbe'],visible=True)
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
            temporary=command_dir/'command.tmp'
            temporary.write_text(json.dumps(dict(op=op,sequence=sequence,**values))+'\n')
            temporary.replace(command_dir/'command.json')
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
                current=control.state()['state']
                claimed={a['id']for a in current['applications']if a['desktop_id']==fixture_id and a['identity_source']=='session_launch'}
                return next((w for w in current['windows'] if w['title'] == 'Luma Modal ' + name
                             and w['buffer'] and w['buffer']['width']and w['application']in claimed), None)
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

            def diagnostic():
                return json.loads((run/'shell-state.json').read_text())

            def by_id(identity):
                return next((w for w in windows() if w['id']==identity), None)

            def opened_menu(identity):
                menu, original, _ = open_window_menu(control, run, identity, ev)
                for _ in range(len(original['items'])+1):
                    selected = wait(lambda: next((item for item in menu()['items'] if item['focused']), None), 'focused window item')
                    if selected['window']==str(identity):
                        break
                    previous = selected['window']
                    ev('key','Down')
                    wait(lambda: any(item['focused'] and item['window']!=previous for item in menu()['items']), 'window focus advances')
                else:
                    raise AssertionError('Original window not reachable')
                assert menu()['opening']==original['opening']
                return menu, original['opening']

            def ready_at_scale(scale, configuration):
                state = control.state()['state']
                output = state['outputs'][0]
                return (output['configuration_id'] == output['presented_configuration_id'] == configuration
                        and output['scale'] == scale
                        and any(w['shell_panel'] == 'dock' and w['mapped'] and w['visible'] and w['buffer']
                                and all(w['buffer'][axis] == w[axis] * scale for axis in ('width', 'height'))
                                for w in state['windows']))

            def point(item, scale):
                root = next(w for w in windows() if w['shell_panel']=='dock' and w['mapped'])
                return window_control_point(item, root, control.request('metrics')['shell_popup_geometry'], scale)

            def layout_snapshot():
                keys = ('id','pid','window_generation','mapped','minimized','maximized','fullscreen',
                        'layout_pending','x','y','width','height')
                return {str(w['id']):{key:w[key] for key in keys} for w in windows()
                        if w['pid']==fixture_pid}

            live, _, _, _ = wait(lambda: presented_shell(control, run), 'initial Shell panels are presented', 25)
            if bundle:
                assert Path('/proc', str(live['shell_pid']), 'cwd').resolve(strict=True) == product
            if not remote:
                ev('windowfocus','--sync',session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'],'actual host focus before launch')
            hover_launcher(control, run, ev, result.setdefault('launcher_target', {}))
            ev('click', 1)
            wait(lambda:diagnostic().get('catalog_popup_visible'),'actual application directory opens')
            wait(lambda:any(entry['desktop_id']==fixture_id for entry in diagnostic().get('application_catalog',[])), 'fixture catalog entry after actual directory refresh')
            ev('key','ctrl+a');ev('type','--clearmodifiers','Window State Probe')
            wait(lambda: len(diagnostic().get('filtered_catalog',[]))==1 and diagnostic()['filtered_catalog'][0]['desktop_id']==fixture_id,'actual fixture search')
            ev('key','Return')
            parent=wait(lambda: window('parent'), 'worker-launched parent mapped and claimed')
            fixture_pid=parent['pid']
            launch=wait(lambda:next((item for item in json.loads((run/'application-service-state.json').read_text())['launches']
                if item['desktop_id']==fixture_id and item.get('pid')==fixture_pid),None),'actual worker launch identity')
            result['fixture_launch']=launch
            other = create('other', size=[500,300])
            parent = window('parent')
            assert parent['parent'] is None and other['parent'] is None
            assert parent['application']==other['application']
            group = next(a for a in control.state()['state']['applications'] if a['id']==parent['application'])
            assert group['identity_source']=='session_launch' and len(group['root_window_ids'])==2
            result['fixture_application'] = group
            if not remote:
                ev('windowfocus','--sync',session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host focus')
            scales = (2,) if args.repeat_mixed_2x else (1, 2)
            cases = ('mixed',)*args.repeat_mixed_2x if args.repeat_mixed_2x else (
                'hide', 'destroy', 'replace', 'mixed', 'unrelated', 'unrelated-activation', 'unrelated-pointer')
            for scale in scales:
                reply = (remote.configure_output(1280,800,scale) if remote else
                    control.request('configure_output',width=1280,height=800,scale=scale))
                assert reply['status']=='accepted'
                wait(lambda: control.state()['state']['outputs'][0]['configuration_id']==reply['configuration_id'], 'output applied')
                wait(lambda: ready_at_scale(scale, reply['configuration_id']), 'new scale presented with the Dock buffer')
                for kind in cases:
                    parent = wait(lambda: (w := window('parent')) and w['mapped'] and w,
                                  'original parent mapped')
                    activate('parent')
                    menu, opening = opened_menu(parent['id'])
                    keyboard_press = kind in ('unrelated', 'unrelated-activation')
                    operation = 'activate' if kind == 'unrelated-activation' else 'maximize'
                    if operation == 'maximize':
                        ev('key','Right')
                        wait(lambda: any(c['focused'] and c['operation']=='minimize' for c in menu()['state_controls']), 'state controls focused')
                        ev('key','Right')
                        fill = wait(lambda: next((c for c in menu()['state_controls'] if c['focused'] and c['operation']=='maximize'), None), 'original Fill focused')
                        assert fill['window']==str(parent['id'])
                    before_action = diagnostic()['window_actions']['last']
                    if keyboard_press:
                        ev('keydown','Return')
                    else:
                        attempt = dict(kind=kind, scale=scale, window=parent['id'], opening=opening)
                        result.setdefault('pointer_attempts', []).append(attempt)
                        target = hover_window_control(control, menu, opening, parent['id'], ev, operation)
                        attempt['before_press'] = target
                        assert target['scale'] == scale and target['hovered'] and target['pointer_buttons_pressed'] == 0
                        press_point = (target['x'], target['y'])
                        ev('mousedown', 1)
                    held = wait(lambda: (d if (d:=diagnostic())['window_actions']['pending']==1 else None), 'real press retained before withdrawal')
                    assert held['window_actions']['inflight']==0
                    if not keyboard_press:
                        attempt['after_press'] = pointer_evidence(control)
                        assert attempt['after_press']['pointer_buttons_pressed'] == 1
                    stage = dict(kind=kind,scale=scale,original=parent,opening=opening,held=held)
                    result.setdefault('stages',[]).append(stage)
                    if keyboard_press or kind == 'unrelated-pointer':
                        command('hide',name='other')
                        wait(lambda: (w := by_id(other['id'])) is None or not w['mapped'],
                             'unselected window withdrawn')
                        def remaining_menu():
                            current = menu()
                            if (current and current['opening'] == opening and current['native_focused']
                                    and [item['window'] for item in current['items']] == [str(parent['id'])]
                                    and current['state_controls']
                                    and all(c['window'] == str(parent['id']) for c in current['state_controls'])):
                                return current
                        wait(remaining_menu, 'original popup with the surviving window')
                    if keyboard_press:
                        def retained():
                            d = diagnostic()
                            live = remaining_menu()
                            if live and d['window_actions']['pending'] == 1:
                                focused = live['items'] if operation == 'activate' else [
                                    c for c in live['state_controls'] if c['operation'] == operation]
                                if any(item['focused'] for item in focused):
                                    return d
                        stage['retained_after_row_removal']=wait(retained,'surviving original press retained')
                        ev('keyup','Return')
                        def applied():
                            last=diagnostic()['window_actions']['last'] or {}
                            return (last if last!=before_action and last.get('event')=='reply'
                                and last.get('window')==str(parent['id']) and last.get('operation')==operation
                                and last.get('status')=='accepted' and last.get('consumed') is True else None)
                        stage['original_reply']=wait(applied,'original held keyboard action accepted')
                        if operation == 'maximize':
                            wait(lambda: (w := by_id(parent['id'])) and w['maximized'] and not w['layout_pending'],
                                 'surviving original target filled')
                            stage['filled_original']=by_id(parent['id'])
                            activate_window_menu(control,run,parent['id'],ev,operation='unmaximize')
                            wait(lambda: (w := by_id(parent['id'])) and not w['maximized'] and not w['layout_pending'],
                                 'original target restored')
                        else:
                            wait(lambda: by_id(parent['id'])['active'], 'surviving original target activated')
                        command('show',name='other')
                        other = wait(lambda: (w := window('other')) and w['mapped'] and w,
                                     'same unselected widget shown')
                        stage['shown_other']=other
                        record(f'unselected row withdrawal at {scale}x preserves original keyboard {operation}')
                        continue
                    if kind=='hide':
                        command('hide',name='parent')
                        wait(lambda: (w := by_id(parent['id'])) is None or not w['mapped'],
                             'original actually withdrawn by hide')
                    elif kind in ('destroy','replace'):
                        destroy('parent')
                        wait(lambda: by_id(parent['id']) is None, 'original Core identity retired')
                        if kind=='replace':
                            replacement = create('parent',size=[600,400])
                            assert replacement['id']!=parent['id'] and replacement['pid']==parent['pid']
                            stage['replacement'] = replacement
                    elif kind == 'unrelated-pointer':
                        def moved_fill():
                            current = remaining_menu()
                            if current:
                                button = next(c for c in current['state_controls'] if c['operation'] == operation)
                                current_point = point(button, scale)
                                if current_point is not None and current_point != press_point:
                                    return current_point
                        stage['original_press_point'] = press_point
                        stage['moved_button_point'] = wait(moved_fill, 'Fill moved under the held pointer after the row withdrew')
                    else:
                        # A pressed Qt button owns mouse delivery, so hovering
                        # another delegate need not change selection. Use real
                        # keyboard navigation during the original mouse hold.
                        ev('key','Up')
                        wait(lambda: any(c['focused'] and c['operation']=='minimize' for c in menu()['state_controls']), 'mixed input moves to first state control')
                        ev('key','Up')
                        wait(lambda: any(item['focused'] and item['window']==str(parent['id']) for item in menu()['items']), 'mixed input returns to original row')
                        current = menu()
                        other_index = next(item['index'] for item in current['items'] if item['window']==str(other['id']))
                        ev('key', 'Down' if other_index > current['current_index'] else 'Up')
                        wait(lambda: menu() and any(item['focused'] and item['window']==str(other['id']) for item in menu()['items'])
                             and all(c['window']==str(other['id']) for c in menu()['state_controls']), 'actual keyboard changes selected window during mouse hold')
                        # Return under the still-held mouse button to the same
                        # Fill control, now displaying the other window target.
                        fill = next(c for c in menu()['state_controls'] if c['operation']=='maximize')
                        position = wait(lambda: point(fill, scale), 'Fill in the same presented popup')
                        ev('mousemove', *position)
                    canceled = wait(lambda: (d if (d:=diagnostic())['window_actions']['pending']==0 else None), 'original QML press canceled')
                    stage['before_release'] = canceled
                    protected = layout_snapshot()
                    ev('mouseup',1)
                    wait(lambda: control.request('metrics')['pointer_buttons_pressed']==0, 'real pointer release delivered')
                    observations = []
                    deadline = time.monotonic()+0.5
                    while time.monotonic()<deadline:
                        now = diagnostic()['window_actions']
                        assert now['pending']==0 and now['inflight']==0
                        assert now['last']==before_action or (now['last'].get('event')=='local_rejection' and now['last'].get('sent') is False), now
                        assert layout_snapshot()==protected, 'Old release changed another or replacement window'
                        observations.append(dict(time_ns=time.monotonic_ns(),actions=now,windows=layout_snapshot()))
                        time.sleep(.02)
                    stage['release_observations'] = observations
                    capture(session['display'],session['xauthority'],run/f'{kind}-{scale}x.png',session['host_window'])
                    if menu():
                        ev('key','Escape')
                    if control.state()['state']['dock_keyboard']['active']:
                        ev('key','Escape')
                    if kind=='hide':
                        command('show',name='parent')
                        shown = wait(lambda: (w := window('parent')) and w['mapped'] and w, 'same parent shown')
                        # Qt can destroy its Wayland role during QWidget.hide;
                        # showing that same widget then creates a new Core ID.
                        stage['shown_parent'] = shown
                        assert shown['pid']==parent['pid']
                    elif kind=='destroy':
                        replacement = create('parent',size=[600,400])
                        assert replacement['id']!=parent['id']
                    elif kind == 'unrelated-pointer':
                        command('show', name='other')
                        other = wait(lambda: (w := window('other')) and w['mapped'] and w,
                                     'same unselected widget shown after the canceled pointer action')
                    # A fresh physical gesture must still apply to its exact
                    # target and the original independent editor must work.
                    stage['before_recovery'] = diagnostic()
                    capture(session['display'],session['xauthority'],run/f'{kind}-{scale}x-recovery-before.png',session['host_window'])
                    fresh = activate_window_menu(control,run,other['id'],ev,operation='maximize',pointer=True)
                    assert fresh['window_action']['action_state']=='submitted'
                    wait(lambda: (w := by_id(other['id'])) and w['maximized'] and not w['layout_pending'],
                         'fresh original other Fill commits')
                    restored = activate_window_menu(control,run,other['id'],ev,operation='unmaximize')
                    wait(lambda: (w := by_id(other['id'])) and not w['maximized'] and not w['layout_pending'],
                         'fresh restore commits')
                    stage['recovery_actions'] = [fresh,restored]
                    activate('other')
                    widget('other','entry',scale)
                    value = f'{kind}-{scale}-live'
                    ev('key','ctrl+a');ev('type','--clearmodifiers',value);text('other',value)
                    assert window('other')['id']==other['id'] and window('other')['pid']==other['pid']
                    record(f'{kind} while Fill held at {scale}x cancels original press and preserves fresh operations')
        result['passed'] = True
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if session:
            try:
                result['failure_shell'] = json.loads((run/'shell-state.json').read_text())
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
                    result['failure_pointer'] = pointer_evidence(control)
                capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as secondary:
                result['capture_error'] = repr(secondary)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as control:
                    result['remote_terminal'] = remote.close(control)
            except Exception as error:
                result.update(passed=False,remote_cleanup_error=repr(error))
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid,signal.SIGTERM)
            stdout,stderr = process.communicate(timeout=20)
            run.mkdir(parents=True,exist_ok=True)
            (run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit'] = process.returncode
        if session:
            owned = [value for key,value in session.items() if key.endswith('_pid') and type(value)is int]
            owned += session.get('remote_pids',[])+([fixture_pid] if fixture_pid else [])
            if display_server_pid is not None:
                owned.append(display_server_pid)
            display_after = {path: path_identity(path) for path in display_paths}
            display_retired = bool(display_paths) and all(display_after[path] != before
                                                         for path, before in display_paths.items())
            remaining_pids = sorted({pid for pid in owned if Path('/proc',str(pid)).exists()})
            runtime_removed = not Path(session['runtime']).exists()
            result['cleanup_details'] = dict(
                display_paths={str(path): dict(before=before, after=display_after[path])
                               for path, before in display_paths.items()},
                display_retired=display_retired, remaining_pids=remaining_pids, runtime_removed=runtime_removed)
            result['cleanup'] = process.returncode==0 and runtime_removed and not remaining_pids and display_retired
            if session['remote']:
                with socket.socket() as probe:
                    result['remote_port_closed'] = probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
                result['cleanup'] &= result['remote_port_closed'] and not (run/'remote-url').exists()
            result['checks'].append(dict(name='owned processes, runtime, displays and remote port cleanup',passed=result['cleanup']))
        display_pins.close()
        result['sources_unchanged'] = all(hashlib.sha256(p.read_bytes()).hexdigest()==result['source_sha256'][str(p.relative_to(ROOT))] for p in sources)
        result['reference_unchanged'] = [path_identity(path) for path in reference_paths] == original_refs
        result['passed'] = (result.get('passed',False) and result.get('cleanup',False)
                            and result['sources_unchanged'] and result['reference_unchanged'])
        run.mkdir(parents=True,exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(run,flush=True)
    return 0 if result['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())

