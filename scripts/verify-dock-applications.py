#!/usr/bin/env python3
"""Real Dock application buttons and native window menus, including live changes."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import traceback

from application_model import SessionApplications, install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f"dock-applications-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    build = ROOT/'.local'/('build-'+run.name); build.mkdir(mode=0o700)
    result = {'scope': 'real Qt Quick application Dock and Wayland popup menus, software winit', 'checks': []}
    session = process = fixture = None
    shells = set()
    sources = [Path(__file__), ROOT/'shell/main.py', ROOT/'shell/Shell.qml', ROOT/'scripts/application_model.py',
        ROOT/'tests/clients/modal_protocol.c', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    try:
        scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
        for name, relative in [('xdg-shell', 'xdg-shell/xdg-shell.xml'), ('xdg-dialog', 'xdg-dialog/xdg-dialog-v1.xml')]:
            protocol = ROOT/'.local/qt-sdk/share/qt6/wayland/protocols'/relative
            for mode, suffix in [('client-header', '-client.h'), ('private-code', '.c')]:
                subprocess.run([str(scanner), mode, str(protocol), str(build/(name+suffix))], check=True)
        binary = build/'protocol'
        subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-I'+str(ROOT/'.local/sysroot/usr/include'),
            '-I'+str(build), str(ROOT/'tests/clients/modal_protocol.c'), str(build/'xdg-shell.c'), str(build/'xdg-dialog.c'),
            '-l:libwayland-client.so.0', '-o', str(binary)], check=True)
        result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-remote', '--output-dir', str(run)],
            env=dict(os.environ, WAYLAND_DEBUG='client'), stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'session', 40)
        manifest = lambda: json.loads((run/'session.json').read_text())
        session = manifest(); shells.add(session['shell_pid']); result['compositor_build'] = session['compositor_build']
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details)); print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def state(): return control.state()['state']
            def window(index): return next((w for w in state()['windows'] if w['title']==f'Luma Protocol {index}'), None)
            def note(): return next((w for w in state()['windows'] if w['title']=='Luma Notes' and w['mapped']), None)
            def shell(): return next((w for w in state()['windows'] if w['role']=='shell' and w['mapped']), None)
            def dock_rows(): return json.loads((run/'shell-state.json').read_text()).get('dock_applications', [])
            def raw_row(): return next((row for row in dock_rows() if window(0)['id'] in row['window_ids']), None)
            wait(lambda: note() and shell() and len(dock_rows())==1, 'Notes is the first Dock application')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], LUMA_MODAL_PROTOCOL_LOG=str(run/'protocol.json'))
            environment.pop('DISPLAY', None); environment.pop('LUMA_CONTROL_TOKEN', None)
            with (run/'protocol.log').open('wb') as log:
                fixture = subprocess.Popen([str(binary)], env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
            sequence = 0
            def client(): return json.loads((run/'protocol.json').read_text())
            def command(line):
                nonlocal sequence
                sequence += 1; fixture.stdin.write((line+'\n').encode()); fixture.stdin.flush()
                wait(lambda: client()['sequence']==sequence, 'protocol '+line)
            def input_to(index):
                wait(lambda: window(index)['active'] and client()['keyboard']==index, 'actual window focus')
                keys = client()['windows'][index]['keys']; ev('key', 'a')
                wait(lambda: client()['windows'][index]['keys']==keys+1, 'actual window keyboard input')
            def activate_note():
                control.request('activate', window=note()['id'])
                wait(lambda: note()['active'], 'Notes active')
            def dock_click(offset=340, scale=1, button=1):
                dock = shell(); ev('mousemove', round((dock['x']+offset)*scale), round((dock['y']+44)*scale), 'click', button)
            def shell_trace():
                restarts = manifest()['shell_restarts']
                return (run/('shell-'+str(restarts)+'.log' if restarts else 'shell.log')).read_text()
            def open_menu(scale=1, via='chevron'):
                offset = len(shell_trace())
                dock_click(394 if via=='chevron' else 340, scale, 3 if via=='right' else 1)
                wait(lambda: shell()['popup_count']>0, 'native Dock window menu')
                return wait(lambda: re.findall(r'xdg_popup@\d+\.configure\((-?\d+), (-?\d+), (\d+), (\d+)\)',
                    shell_trace()[offset:]), 'actual native popup configure')[-1]
            def popup_buffer(width, height):
                return re.findall(r'wl_shm_pool@\d+\.create_buffer\(new id wl_buffer@\d+, \d+, '
                    +str(width)+', '+str(height)+r', \d+, \d+\)', shell_trace())
            def select(index):
                for _ in range(index+1): ev('key', 'Down')
                ev('key', 'Return')
                wait(lambda: shell()['popup_count']==0, 'menu closes after selection')
            wait(lambda: window(0) and window(0)['mapped'] and raw_row(), 'raw window in Dock')
            before_row = raw_row()['id']; before_application = window(0)['application']
            install_fixture_entry(run/'data', 'org.luma.DockProbe.desktop', 'Dock Probe', [binary])
            model = SessionApplications(data_home=run/'data')
            model.track(fixture, 'org.luma.DockProbe.desktop', 'test', 'Dock Probe', ['org.luma.ModalProtocol'])
            activate_note()
            dock = shell(); ev('mousemove', dock['x']+340, dock['y']+44, 'mousedown', 1)
            model.update(control)
            wait(lambda: raw_row()['application_id']!=before_application and raw_row()['desktop_id']=='org.luma.DockProbe.desktop', 'held button updates identity')
            assert raw_row()['id']==before_row
            ev('mouseup', 1); input_to(0)
            record('held pointer survives launch identity registration and activates the new application ID', dock_row=before_row)

            command('create 1 -1 0'); wait(lambda: window(1) and window(1)['mapped'], 'second independent window')
            model.update(control)
            wait(lambda: len(dock_rows())==2 and raw_row()['window_count']==2, 'two windows share one Dock application')
            group_id = window(0)['application']; assert window(1)['application']==group_id
            open_menu(); capture(session['display'], session['xauthority'], run/'menu.png', session['host_window'])
            select(0); input_to(0)
            open_menu(via='right'); select(1); input_to(1)
            activate_note(); dock_click(); input_to(1)
            record('one application button groups two roots; native chevron and right-click menus select each window, main click activates MRU')

            control.request('minimize', window=window(0)['id']); wait(lambda: window(0)['minimized'], 'first window minimized')
            wait(lambda: raw_row()['window_count']==2, 'minimized member remains in chooser')
            open_menu(); select(0); input_to(0); assert not window(0)['minimized']
            control.request('minimize', window=window(1)['id']); control.request('minimize', window=window(0)['id'])
            wait(lambda: raw_row()['minimized'], 'whole application minimized indicator')
            dock_click(); input_to(0); assert not window(0)['minimized'] and window(1)['minimized']
            record('chooser restores a selected minimized window; application button restores the last active root from an entirely minimized group')

            open_menu(); command('destroy 1')
            wait(lambda: not window(1) and raw_row()['window_count']==1, 'open menu removes destroyed member')
            select(0); input_to(0)
            assert window(0)['application']==group_id and raw_row()['id']==before_row
            record('destroying a member while its menu is open preserves the surviving item, button and application identity')

            command('create 1 -1 0'); wait(lambda: window(1) and window(1)['mapped'], 'replacement member')
            model.update(control); wait(lambda: raw_row()['window_count']==2, 'replacement joins chooser')
            open_menu()
            old = manifest()['shell_pid']; os.kill(old, signal.SIGKILL)
            wait(lambda: manifest()['shell_pid']!=old and shell() and shell()['pid']==manifest()['shell_pid'], 'Shell restarts with open popup')
            shells.add(manifest()['shell_pid'])
            wait(lambda: len(dock_rows())==2 and raw_row()['window_count']==2, 'new Shell reconstructs grouped Dock')
            assert window(0)['application']==window(1)['application']==group_id
            assert not control.request('metrics')['pointer_grabbed']
            open_menu(); select(1); input_to(1)
            record('Shell crash with an open native menu clears its grab and reconstructs grouping and selection without losing application IDs')

            change = control.request('configure_output', width=640, height=480, scale=2)
            wait(lambda: state()['outputs'][0]['configuration_id']==change['configuration_id'], '2x output')
            wait(lambda: shell()['buffer']['width']==1040, 'native 2x Dock buffer')
            geometry = list(map(int, open_menu(2)))
            wait(lambda: popup_buffer(geometry[2]*2, geometry[3]*2), 'reused popup has a native 2x buffer')
            result['popup_2x_buffer'] = popup_buffer(geometry[2]*2, geometry[3]*2)[-1]
            capture(session['display'], session['xauthority'], run/'menu-2x.png', session['host_window'])
            dock = shell()
            ev('mousemove', (dock['x']+geometry[0]+40)*2, (dock['y']+geometry[1]+13)*2, 'click', 1)
            wait(lambda: shell()['popup_count']==0, '2x actual menu item click'); input_to(0)
            open_menu(2); ev('key', 'Escape'); wait(lambda: shell()['popup_count']==0, 'Escape closes chooser')
            assert not control.request('metrics')['pointer_grabbed']
            dock_click(scale=2); input_to(0)
            record('2x smaller output gives a previously hidden popup a native 2x buffer and accepts real item clicks, Escape and application activation')

            geometry = list(map(int, open_menu(2)))
            change = control.request('configure_output', width=640, height=480, scale=1.5)
            wait(lambda: state()['outputs'][0]['configuration_id']==change['configuration_id'], 'live menu fractional output')
            wait(lambda: popup_buffer(round(geometry[2]*1.5), round(geometry[3]*1.5)), 'open popup has fractional native buffer')
            result['popup_1_5x_buffer'] = popup_buffer(round(geometry[2]*1.5), round(geometry[3]*1.5))[-1]
            select(1); input_to(1)
            open_menu(1.5); ev('key', 'Escape'); wait(lambda: shell()['popup_count']==0, 'close window chooser')
            wait(lambda: window(1)['active'], 'Escape returns keyboard focus to the original application')
            # The chooser now returns borrowed focus to its application. Give
            # the Shell explicit focus to isolate its existing local key path;
            # this is not evidence of a global keyboard entry into the Dock.
            assert control.request('activate', window=shell()['id'])['status']=='accepted'
            wait(lambda: shell()['active'], 'explicit Shell keyboard focus for local traversal')
            ev('key', 'shift+Tab', 'Down'); wait(lambda: shell()['popup_count']>0, 'keyboard Down opens window chooser')
            select(0); input_to(0)
            record('an open menu follows a 1.5x output change; Escape restores the application; explicit Shell focus permits local traversal and Down selection')

            open_menu(1.5); command('destroy 1'); command('destroy 0')
            wait(lambda: len(dock_rows())==1 and shell()['popup_count']==0, 'last member removes button and open menu')
            dock_click(230, 1.5)
            wait(lambda: note()['active'], 'remaining Notes button')
            w = note(); ev('mousemove', round((w['x']+100)*1.5), round((w['y']+180)*1.5), 'click', 1)
            ev('type', '--clearmodifiers', 'dock-survived')
            wait(lambda: (run/'input.txt').read_text()=='dock-survived', 'remaining application input')
            record('last window destruction closes its menu and removes the application button while another application remains editable')
            result['final_state'] = state()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control: result['failure_state'] = control.state()['state']
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure: result['capture_error'] = str(failure)
    finally:
        if fixture and fixture.poll() is None:
            os.killpg(fixture.pid, signal.SIGTERM); fixture.wait(timeout=10)
        current = manifest() if session else None
        if process:
            if process.poll() is None: os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=30)
        if current:
            pids = [v for k, v in current.items() if k.endswith('_pid') and isinstance(v, int)]
            result['cleanup'] = not Path(current['runtime']).exists() and all(not Path('/proc', str(pid)).exists()
                for pid in [*pids, *shells, *current.get('remote_pids', []), *([fixture.pid] if fixture else [])])
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n'); print(run, flush=True)
    if not result.get('passed'): raise SystemExit(result.get('error', 'Dock validation or cleanup failed'))


if __name__=='__main__': main()
