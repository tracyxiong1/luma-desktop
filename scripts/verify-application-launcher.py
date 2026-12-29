#!/usr/bin/env python3
"""Real Shell directory/search/launch, failures, no-window state and recovery."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import time
import traceback

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f'application-launcher-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT/'scripts/application_model.py', ROOT/'scripts/application_service.py',
               ROOT/'scripts/desktop_catalog.py', ROOT/'scripts/application_process.py', ROOT/'scripts/run-session.py',
               ROOT/'scripts/validation_dock.py', ROOT/'shell/catalog_search.py', ROOT/'shell/main.py',
               ROOT/'shell/Shell.qml', ROOT/'tests/clients/launcher_probe.py',
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(scope='real Qt Quick application directory and process lifecycle, private software Wayland session', checks=[],
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})
    process, session = None, None
    shells, launched_pids = set(), set()
    fixture_id = 'org.luma.LauncherProbe.desktop'
    try:
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--max-output-size', '3200x2400', '--output-dir', str(run)],
            env=dict(os.environ, WAYLAND_DEBUG='client', LUMA_VERIFY_NOTE_DIGEST='1'),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'session manifest', 40)
        manifest = lambda: json.loads((run/'session.json').read_text())
        session = manifest(); shells.add(session['shell_pid']); result['compositor_build'] = session['compositor_build']
        def diagnostic():
            return json.loads((run/'shell-state.json').read_text()) if (run/'shell-state.json').exists() else {}
        def service():
            return json.loads((run/'application-service-state.json').read_text())
        def entry(identity):
            return next((row for row in diagnostic().get('application_catalog', []) if row['desktop_id'] == identity), None)
        def launch(identity=fixture_id):
            return next((row for row in reversed(service()['launches']) if row['desktop_id'] == identity), None)
        def probe():
            path = run/'applications'/launch()['instance']/'probe.json'
            return json.loads(path.read_text()) if path.exists() else None
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details)); print(name, flush=True)
        def install(identity, name, argv, **options):
            return install_fixture_entry(run/'data', identity, name, argv, visible=True, **options)
        def command(action, **values):
            state = probe(); sequence = state['command_sequence']+1
            path = run/'applications'/launch()['instance']/'command.json'
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(command=action, sequence=sequence, **values)))
            temporary.replace(path)
            if action != 'exit':
                wait(lambda: probe()['command_sequence'] == sequence, 'fixture command '+action)
        with ControlClient(session['runtime']) as control:
            def state(): return control.state()['state']
            def shell(): return next((row for row in state()['windows'] if row['role']=='shell' and row['mapped']), None)
            def windows(): return [row for row in state()['windows'] if row['role']=='application' and row['mapped']]
            def fixture_windows(): return [row for row in windows() if row['pid']==launch()['pid']]
            def dock(): return diagnostic().get('dock_applications', [])
            def fixture_row(): return next((row for row in dock() if row['desktop_id']==fixture_id), None)
            def open_directory(query, scale=1):
                if diagnostic().get('catalog_popup_visible'):
                    ev('key', 'Escape'); wait(lambda:not diagnostic().get('catalog_popup_visible'), 'previous directory closes')
                window = shell()
                button = diagnostic()['switcher_ui']['buttons']['launcher']
                ev('mousemove', round((window['x']+button['x']+button['width']/2)*scale),
                   round((window['y']+button['y']+button['height']/2)*scale), 'click', 1)
                wait(lambda:diagnostic().get('catalog_popup_visible') and shell()['popup_count']>0, 'native application directory')
                ev('key', 'ctrl+a'); ev('type', '--clearmodifiers', query)
                wait(lambda:diagnostic().get('catalog_query')==query, 'real search text')
                return wait(lambda:diagnostic().get('filtered_catalog'), 'search result')
            def enter(): ev('key', 'Return')
            wait(lambda:shell() and diagnostic().get('application_service_ready'), 'Shell and launch service')
            ev('windowfocus', '--sync', session['host_window'])
            assert not windows()
            for invalid in [dict(command='hello', id=1, version=1, token='错误'),
                            dict(command='hello', id=1, version=1, token=[]), [], {'id': True}]:
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(3); peer.connect(str(Path(session['runtime'])/'applications.sock'))
                    peer.sendall((json.dumps(invalid)+'\n').encode())
                    assert peer.recv(1)==b''
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(3); peer.connect(str(Path(session['runtime'])/'applications.sock'))
                try:
                    peer.sendall(b'x'*20000)
                    assert peer.recv(1)==b''
                except (BrokenPipeError, ConnectionResetError):
                    pass
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(3); peer.connect(str(Path(session['runtime'])/'applications.sock'))
                reader = peer.makefile('rb')
                def request(number, name, **fields):
                    peer.sendall((json.dumps(dict(id=number, command=name, **fields))+'\n').encode())
                    while True:
                        response = json.loads(reader.readline())
                        if response.get('event')=='reply' and response.get('id')==number:
                            return response
                hello = request(1, 'hello', version=1, token=(Path(session['runtime'])/'control.token').read_text())
                assert hello['status']=='accepted'
                assert request(2, 'launch', epoch='stale', desktop_id='org.luma.Notes.desktop')['status']=='rejected'
                assert request(3, 'launch', epoch=hello['epoch'], desktop_id='../outside.desktop')['status']=='rejected'
                assert request(4, 'refresh', epoch=hello['epoch'])['status']=='accepted'
                reader.close()
            assert not service()['launches'] and diagnostic()['application_service_ready']
            record('invalid authentication, non-ASCII/type-confused tokens, oversized messages, stale epochs and unknown desktop IDs are rejected without launching processes or losing the Shell service')
            rows = open_directory('lUmA nOtEs')
            assert len(rows)==1 and rows[0]['desktop_id']=='org.luma.Notes.desktop'
            enter()
            note = wait(lambda:next((window for window in windows() if window['title']=='Luma Notes'), None), 'Notes launched from Shell')
            wait(lambda:entry('org.luma.Notes.desktop')['state']=='running' and not diagnostic()['catalog_popup_visible'], 'launch completes and directory closes')
            launched_pids.add(note['pid'])
            ev('mousemove', note['x']+100, note['y']+180, 'click', 1); ev('type', '--clearmodifiers', 'launched-notes')
            note_launch = launch('org.luma.Notes.desktop')
            directory = run/'applications'/note_launch['instance']
            wait(lambda: json.loads((directory/'ime.json').read_text())['note']['text_sha256']
                 == hashlib.sha256(b'launched-notes').hexdigest(), 'launched Notes actual input')
            assert not (directory/'input.txt').exists() and 'launched-notes' not in (directory/'ime.json').read_text()
            record('actual Dock button opens a native application directory; mixed-case search and Enter launch Notes into the private session with real editable input')

            missing = run/'missing-probe'
            install(fixture_id, 'Launcher Probe', [str(missing)], app_ids=['org.luma.LauncherProbe'])
            original_row, = open_directory('Launcher Probe')
            failure = wait(lambda:(row:=entry(fixture_id)) and row['state']=='unavailable' and row, 'visible executable error')
            assert diagnostic()['catalog_popup_visible'] and 'executable' in failure['detail'] and launch() is None
            assert not failure['entry_fingerprint'] and failure['launch_blocked']
            capture(session['display'], session['xauthority'], run/'launch-failure.png', session['host_window'])
            record('a missing executable stays in the ranked list with its specific error and no launch instance')

            literal = ['argument with spaces', 'literal$HOME', '100%', '`not a command`']
            install(fixture_id, 'Launcher Probe', [str(ROOT/'.local/venv/bin/python'), str(ROOT/'tests/clients/launcher_probe.py'), '--delay-ms', '3500', *literal], app_ids=['org.luma.LauncherProbe'])
            # Discovery refreshes the open query as the installed entry changes.
            # A new gesture authorizes the now-visible declaration.
            refreshed = wait(lambda:next((row for row in diagnostic()['filtered_catalog']
                if row['desktop_id']==fixture_id and row['entry_fingerprint'] and not row['launch_blocked']), None),
                'the same open list refreshes the repaired application')
            assert refreshed['id'] == original_row['id'] and launch() is None
            assert diagnostic()['catalog_popup_visible'] and diagnostic()['catalog_query']=='Launcher Probe'
            enter()
            pending = wait(lambda:(row:=launch()) and row['state']=='starting' and row['pid'] and row, 'retry starts real process')
            launched_pids.add(pending['pid'])
            stable_dock = wait(lambda:(row:=fixture_row()) and row['launch_state']=='starting' and row['id'], 'starting Dock row')
            # Repeated launch while starting is idempotent for this direct instance.
            enter()
            wait(lambda:entry(fixture_id)['state']=='running_no_window', 'live process before first window')
            assert launch()['pid']==pending['pid'] and len([item for item in service()['launches'] if item['desktop_id']==fixture_id])==1
            wait(lambda:entry(fixture_id)['state']=='running' and len(fixture_windows())==1, 'delayed real window')
            assert fixture_row()['id']==stable_dock
            assert probe()['argv']==literal and not probe()['control_token_present']
            assert probe()['runtime']==session['runtime'] and probe()['data_home']==str(run/'data') and probe()['bus']==session['dbus_address']
            assert probe()['state_home']==str(run/'state')
            record('the same result refreshes after repair and a new press starts one real process with intact argv and Dock identity', pid=pending['pid'])

            wait(lambda:fixture_windows()[0]['active'], 'fixture actual focus')
            ev('type', '--clearmodifiers', 'first-window')
            wait(lambda:probe()['windows'][0]['text']=='first-window', 'launched Qt input')
            ev('key', 'ctrl+n')
            wait(lambda:len(fixture_windows())==2 and fixture_row()['window_count']==2, 'launched two-window group')
            assert len({window['application'] for window in fixture_windows()})==1
            record('launched application receives actual keyboard input and its second real Qt window joins the existing Dock application')

            ev('key', 'ctrl+w')
            wait(lambda:len(fixture_windows())==1, 'second window hidden')
            original = fixture_windows()[0]
            if not original['active']:
                activate_window(control, run, original['id'], ev)
            ev('key', 'ctrl+w')
            wait(lambda:entry(fixture_id)['state']=='running_no_window' and not fixture_windows(), 'last window hidden while process lives')
            assert Path('/proc',str(pending['pid'])).exists() and fixture_row()['window_count']==0
            assert fixture_row()['id']==stable_dock
            old_shell = manifest()['shell_pid']; os.kill(old_shell, signal.SIGKILL)
            def restarted():
                current = manifest()
                return current['shell_pid']!=old_shell and shell() and shell()['pid']==current['shell_pid'] and diagnostic().get('application_service_ready') and current
            updated = wait(restarted, 'Shell recovery with no application windows')
            shells.add(updated['shell_pid'])
            wait(lambda:fixture_row() and fixture_row()['launch_state']=='running_no_window', 'recovered no-window Dock entry')
            assert launch()['instance']==pending['instance'] and launch()['pid']==pending['pid']
            command('show'); wait(lambda:entry(fixture_id)['state']=='running' and fixture_windows(), 'same process remaps')
            record('closing all real windows preserves the live no-window instance; Shell SIGKILL/recovery retains it and a later window rejoins the same launch')

            command('exit', code=28)
            wait(lambda:entry(fixture_id)['state']=='failed' and launch()['exit_code']==28, 'actual nonzero process exit')
            open_directory('Launcher Probe'); enter()
            next_launch = wait(lambda:(row:=launch()) and row['pid'] and row['pid']!=pending['pid'] and row, 'failure retry creates fresh process')
            launched_pids.add(next_launch['pid'])
            wait(lambda:entry(fixture_id)['state']=='running', 'retry maps')
            command('exit', code=0)
            wait(lambda:entry(fixture_id)['state']=='exited' and not fixture_row(), 'successful exit removes Dock entry')
            wait(lambda:not Path('/proc',str(next_launch['pid'])).exists(), 'exited leader reaped after its group cleanup grace', 3)
            record('a non-Chrome exit code 28 remains a retryable failure; retry uses a fresh instance, and exit code 0 removes the Dock button')

            unsupported_id = 'org.2luma.Unsupported.desktop'
            path = install(unsupported_id, 'Unsupported D-Bus Application', ['/bin/true'])
            path.write_text(path.read_text()+'DBusActivatable=true\n')
            open_directory('Unsupported D-Bus Application'); enter()
            wait(lambda:entry(unsupported_id)['state']=='unavailable', 'visible unsupported D-Bus launch')
            assert launch(unsupported_id) is None and 'D-Bus' in entry(unsupported_id)['detail']
            record('an invalid D-Bus name is a visible launch failure and never substitutes the Exec command')
            identity_id = 'org.luma.InvalidIdentity.desktop'
            install(identity_id, '中'*100, ['/bin/true'])
            open_directory(identity_id); enter()
            wait(lambda:entry(identity_id)['state']=='unavailable', 'unsupported identity is visible')
            assert launch(identity_id) is None and 'UTF-8' in entry(identity_id)['detail']
            record('a localized name beyond the core identity byte limit produces a visible pre-launch failure instead of launching an ungroupable window')


            popup_buffers = []
            for scale in (2, 1.5):
                ev('key','Escape'); wait(lambda:not diagnostic()['catalog_popup_visible'], 'close before scale')
                change = control.request('configure_output', width=800 if scale==2 else 640, height=600 if scale==2 else 480, scale=scale)
                assert change['status']=='accepted'
                def scaled_desktop():
                    snapshot = state()
                    output = snapshot['outputs'][0]
                    dock_window = next((w for w in snapshot['windows'] if w['role'] == 'shell' and w['mapped']), None)
                    # The Dock adapts to the running applications and available space.
                    return (output['presented_configuration_id'] == change['configuration_id']
                            and dock_window and dock_window.get('buffer')
                            and all(dock_window['buffer'][axis] == round(dock_window[axis] * scale)
                                    for axis in ('width', 'height')))
                wait(scaled_desktop, 'scaled desktop')
                rows = open_directory('Luma Notes', scale)
                assert len(rows)==1
                # Mouse-select the first item using the native popup's logical position.
                w = shell()
                current = manifest()
                trace = (run/(f"shell-{current['shell_restarts']}.log" if current['shell_restarts'] else 'shell.log')).read_text()
                geometry = list(map(int, re.findall(r'xdg_popup@\d+\.configure\((-?\d+), (-?\d+), (\d+), (\d+)\)', trace)[-1]))
                output = state()['outputs'][0]
                left, top = w['x'] + geometry[0], w['y'] + geometry[1]
                width, height = geometry[2:]
                assert width == 480 and 0 < height <= 484, geometry
                assert 0 <= left < left + width <= output['width'], geometry
                assert output['work_area']['y'] <= top < top + height <= w['y'], geometry
                expected_width, expected_height = round(geometry[2]*scale), round(geometry[3]*scale)
                def native_buffer():
                    log = (run/(f"shell-{current['shell_restarts']}.log" if current['shell_restarts'] else 'shell.log')).read_text()
                    return re.findall(r'wl_shm_pool@\d+\.create_buffer\(new id wl_buffer@\d+, \d+, '+str(expected_width)+', '+str(expected_height)+r', \d+, \d+\)', log)
                popup_buffers.append(wait(native_buffer, 'native scaled application directory buffer')[-1])
                capture(session['display'], session['xauthority'], run/f'directory-{scale}x.png', session['host_window'])
                ev('mousemove', round((w['x']+geometry[0]+160)*scale), round((w['y']+geometry[1]+100)*scale), 'click', 1)
                wait(lambda:not diagnostic()['catalog_popup_visible'] and next(window for window in windows() if window['pid']==note['pid'])['active'], 'scaled directory pointer activation')
                capture(session['display'], session['xauthority'], run/f'launcher-{scale}x.png', session['host_window'])
            record('the native application directory resizes to a smaller output, uses native 2x and 1.5x buffers, and can search and mouse-activate a real application', buffers=popup_buffers)
            result['final_service_state'] = service()
            result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
                result['failure_shell'] = diagnostic()
                result['failure_service'] = service()
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure:
                result['capture_error'] = str(failure)
    finally:
        current = manifest() if session else None
        if session and (run/'application-service-state.json').exists():
            launched_pids.update(item['pid'] for item in service()['launches'] if item['pid'])
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            output, error = process.communicate(timeout=30)
            if error:
                (run/'launcher-stderr.log').write_bytes(error)
        if current:
            pids = [value for key, value in current.items() if key.endswith('_pid') and isinstance(value,int)]
            result['cleanup'] = not Path(current['runtime']).exists() and all(not Path('/proc',str(pid)).exists()
                for pid in [*pids, *shells, *launched_pids, *current.get('remote_pids', [])])
            result['launched_pids'] = sorted(launched_pids)
            result['passed'] = result.get('passed', False) and result['cleanup']
        result['sources_unchanged'] = all(hashlib.sha256(path.read_bytes()).hexdigest()==result['source_sha256'][str(path.relative_to(ROOT))] for path in sources)
        result['passed'] = result.get('passed', False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'Application launcher verification or cleanup failed'))


if __name__=='__main__':
    main()
