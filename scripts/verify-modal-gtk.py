#!/usr/bin/env python3
"""Real GTK3 modal state changes, input, lifecycle and CSD resize."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from gtk3_runtime import apply as apply_gtk3
from releasectl import Releases
from validation import path_identity, verifier_session_env, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--backend', choices=['wayland', 'x11'], default='wayland')
    parser.add_argument('--gtk3', choices=['system', 'luma'])
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug',
                        help='build profile for a source checkout')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--check-gtk-parent-unset', action='store_true',
                        help='check explicit parent removal, including the native Wayland protocol request')
    parser.add_argument('--nested-parent', action='store_true',
                        help='exercise native Wayland inheritance when a modal middle window is withdrawn')
    args = parser.parse_args()
    if args.nested_parent and args.backend != 'wayland':
        parser.error('--nested-parent uses the Wayland toplevel parent hierarchy')
    run = ROOT / '.local/verification' / f"modal-gtk-{args.backend}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    process = fixture = session = remote = None
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in references]
    result = {'scope': f'GTK 3.24.38 {args.backend} modal hints, software backend',
              'remote_input': args.remote_input, 'checks': []}
    product_root, bundle = ROOT, None
    launch = [str(ROOT/'scripts/run-session.sh')]
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(bundle_name)
        launch = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                  'launch', '--bundle', bundle_name, '--']
        result['installed_bundle'] = dict(name=bundle_name, commit=bundle['commit'], profile=bundle['profile'])
    try:
        flags = ['--with-x11'] if args.backend == 'x11' else []
        if bundle is None:
            flags += ['--profile', args.profile]
        flags += ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        if args.gtk3:
            flags += ['--gtk3', args.gtk3]
        process = subprocess.Popen([*launch, '--with-demo', *flags,
            '--output-dir', str(run)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=verifier_session_env(), start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session', 40)
        session = json.loads((run / 'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        result['gtk3_runtime'] = session.get('gtk3_runtime')
        if bundle:
            binary = Path(f'/proc/{session["compositor_pid"]}/exe').resolve(strict=True)
            assert binary == product_root/'target'/bundle['profile']/'luma-compositor'
            if 'gtk3' in bundle and args.gtk3 != 'system':
                runtime = result['gtk3_runtime']
                assert Path(runtime['libdir']).is_relative_to(product_root)
                assert runtime['libraries']==bundle['gtk3']['libraries']
        compat = product_root / '.local/compat/usr'
        environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
            DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], GDK_BACKEND='wayland', GTK_CSD='1', GTK_IM_MODULE='simple',
            WAYLAND_DEBUG='client' if args.check_gtk_parent_unset or args.nested_parent else
            os.environ.get('LUMA_GTK_MODAL_DEBUG', '0'),
            PYTHONPATH=str(compat / 'lib/python3/dist-packages'),
            GI_TYPELIB_PATH=str(compat / 'lib/x86_64-linux-gnu/girepository-1.0'),
            LD_LIBRARY_PATH=str(compat / 'lib/x86_64-linux-gnu') + ':' + os.environ.get('LD_LIBRARY_PATH', ''),
            XDG_CONFIG_HOME=str(run / 'fixture-config'), XDG_CACHE_HOME=str(run / 'fixture-cache'),
            LUMA_GTK_TITLE='Luma GTK Modal', LUMA_GTK_STATE_LOG=str(run / 'gtk-state.json'),
            LUMA_GTK_GEOMETRY_LOG=str(run / 'gtk-geometry.json'))
        environment.pop('DISPLAY', None)
        if args.backend == 'x11':
            environment.update(GDK_BACKEND='x11', GTK_IM_MODULE='gtk-im-context-simple',
                               DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
            environment.pop('WAYLAND_DISPLAY', None)
        apply_gtk3(environment, result['gtk3_runtime'])
        with (run / 'fixture.log').open('wb') as log:
            fixture = subprocess.Popen(['/usr/bin/python3', str(product_root / 'tests/clients/gtk_modal_probe.py')],
                env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        def client():
            if fixture.poll() is not None:
                raise RuntimeError(f'GTK fixture exited with {fixture.returncode}; see fixture.log')
            path = run / 'gtk-state.json'
            return json.loads(path.read_text()) if path.exists() else {}
        sequence = 0
        def command(op, **values):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((json.dumps(dict(sequence=sequence, op=op, **values)) + '\n').encode())
            fixture.stdin.flush()
            wait(lambda: client().get('sequence') == sequence, 'GTK command ' + op)
        def ev(*args):
            if remote:
                remote.input(*args)
            else:
                subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                    XAUTHORITY=session['xauthority']), check=True, capture_output=True, timeout=5)
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details))
            print(name, flush=True)
        with ControlClient(session['runtime']) as control, ExitStack() as input_stack:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                input_stack.callback(remote.close, control)

            def windows():
                return control.state()['state']['windows']

            def configure_output(width, height, scale):
                if remote:
                    configuration = remote.configure_output(width, height, scale)
                else:
                    configuration = control.request('configure_output', width=width, height=height, scale=scale)
                assert configuration['status'] == 'accepted', configuration
                wait(lambda: control.state()['state']['outputs'][0]['configuration_id']
                     == configuration['configuration_id'], 'committed output configuration')

            def work_area():
                area = control.state()['state']['outputs'][0]['work_area']
                return [area[key] for key in ('x', 'y', 'width', 'height')]

            def window(title):
                return next((w for w in windows() if w['title'] == title and w['buffer'] and w['buffer']['width']), None)
            def parent():
                return next((w for w in windows() if w['title'] == 'Luma GTK Modal'), None)
            def dialog():
                return window('Luma GTK Modal Dialog')
            def activate(w, expected):
                target = wait(lambda: next((entry for entry in windows() if entry['title'] == expected), None),
                              'expected GTK or Notes window identity')
                result.setdefault('menu_actions', []).append(activate_window_menu(
                    control, run, w['id'], ev, expected_window_id=target['id']))
            def widget(name, scale=1):
                w = parent(); box = json.loads((run / 'gtk-geometry.json').read_text())[name]
                offset = w['geometry_offset']
                ev('mousemove', round((w['x'] - offset['x'] + box[0] + 12) * scale),
                   round((w['y'] - offset['y'] + box[1] + box[3] // 2) * scale), 'click', 1)
            def open_dialog(scale=1):
                activate(parent(), 'Luma GTK Modal')
                widget('dialog_button', scale)
                wait(lambda: dialog() and dialog()['active'], 'GTK dialog')
                assert dialog()['modal_hint'] and parent()['blocked_by'] == dialog()['id']

            wait(lambda: client() and parent() and window('Luma Notes'), 'clients mapped')
            if result['gtk3_runtime']:
                runtime = result['gtk3_runtime']
                maps = Path(f'/proc/{fixture.pid}/maps').read_text().splitlines()
                loaded = {}
                for name, expected in runtime['libraries'].items():
                    path = Path(runtime['libdir']) / name
                    assert any(row.endswith(' ' + str(path)) for row in maps), name
                    loaded[name] = hashlib.sha256(path.read_bytes()).hexdigest()
                    assert loaded[name] == expected, name
                record('GTK fixture maps both selected GTK3 libraries', libraries=loaded)
            def dock_ready():
                path = run / 'shell-state.json'
                if not path.is_file():
                    return None
                diagnostic = json.loads(path.read_text())
                if not diagnostic.get('application_service_ready'):
                    return None
                presented = control.request('metrics')['presented_windows']
                return any(w['shell_panel'] == 'dock' and w['id'] in presented for w in windows())

            wait(dock_ready, 'the registered Dock has presented its first frame')
            if args.backend == 'x11':
                wait(lambda: window('Luma X11 Probe'), 'launcher X11 client mapped')
            wait(lambda: (run / 'gtk-geometry.json').exists(), 'GTK controls laid out')
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host keyboard focus')
            original = parent()
            activate(original, 'Luma GTK Modal')
            floating = [original[k] for k in ['x','y','width','height']]
            work = work_area()
            command('layout', mode='maximize')
            wait(lambda: parent()['maximized'] and not parent()['layout_pending'] and
                 [parent()[k] for k in ['x','y','width','height']] == work, 'GTK fills work area')
            command('layout', mode='fullscreen')
            wait(lambda: parent()['fullscreen'] and not parent()['layout_pending'] and
                 [parent()[k] for k in ['x','y','width','height']] == [0,0,1280,800], 'GTK fullscreen')
            assert parent()['maximized']
            command('geometry');widget('entry');ev('type','--clearmodifiers','layout')
            wait(lambda:client()['text']=='layout','GTK fullscreen input')
            ev('key','ctrl+a','BackSpace');wait(lambda:client()['text']=='','clear layout text')
            command('layout',mode='unfullscreen')
            wait(lambda: parent()['maximized'] and not parent()['fullscreen'] and not parent()['layout_pending']
                 and [parent()[k] for k in ['x', 'y', 'width', 'height']] == work, 'GTK returns to fill')
            command('layout',mode='unmaximize')
            wait(lambda:not parent()['maximized'] and not parent()['layout_pending'] and
                 [parent()[k] for k in ['x','y','width','height']]==floating,'GTK floating rectangle restored')
            command('geometry')
            record('GTK CSD fill/fullscreen and nested state restoration preserve the exact rectangle and real input')
            if args.backend == 'x11':
                from x11_layout_checks import check_layout
                check_layout(control, session, run, command, client, ev, record, configure_output, work_area)
            command('minimize')
            if args.backend == 'x11':
                xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
                def properties():
                    return subprocess.check_output(['xprop', '-id', str(parent()['x11_id']), 'WM_STATE', '_NET_WM_STATE'], env=xenv, text=True)
                wait(lambda: 'Iconic' in properties() and '_NET_WM_STATE_HIDDEN' in properties(), 'X11 Iconic/Hidden properties')
            wait(lambda: parent()['minimized'] and not parent()['active'], 'GTK iconify request')
            wait(lambda: original['id'] not in control.request('metrics')['presented_windows'], 'GTK hidden frame')
            assert parent()['mapped']
            if args.backend == 'wayland':
                assert parent()['buffer']['width']
            activate(parent(), 'Luma GTK Modal')
            widget('entry'); ev('type', '--clearmodifiers', 'restored')
            wait(lambda: client()['text'] == 'restored', 'restored GTK input')
            ev('key', 'ctrl+a', 'BackSpace')
            wait(lambda: client()['text'] == '', 'clear GTK setup text')
            assert parent()['id'] == original['id']
            if args.backend == 'x11':
                restored_properties = properties()
                assert 'Normal' in restored_properties and '_NET_WM_STATE_HIDDEN' not in restored_properties, restored_properties
                client_lists = subprocess.check_output(['xprop', '-root', '_NET_CLIENT_LIST', '_NET_CLIENT_LIST_STACKING'], env=xenv, text=True)
                for line in client_lists.splitlines():
                    ids = re.findall(r'0x[0-9a-fA-F]+', line)
                    assert len(ids) == len(set(ids)), client_lists
            record('GTK iconify retains its role and restores actual input with the same window ID')
            open_dialog()
            activate(parent(), 'Luma GTK Modal Dialog')
            widget('entry')
            ev('type', '--clearmodifiers', 'modal')
            wait(lambda: client()['dialog_text'] == 'modal', 'dialog input after parent click')
            assert client()['text'] == '' and dialog()['active']
            record('GTK modal hint redirects parent activation and click; real text stays in dialog')

            note = window('Luma Notes')
            activate(note, 'Luma Notes')
            ev('mousemove', note['x'] + 100, note['y'] + 180, 'click', 1)
            ev('type', '--clearmodifiers', 'unrelated')
            note_text = run / 'input.txt'
            wait(lambda: note_text.is_file() and note_text.read_text() == 'unrelated', 'other application input')
            activate(parent(), 'Luma GTK Modal Dialog')
            record('another application remains usable while GTK modal exists')

            command('modal', enabled=False)
            wait(lambda: not dialog()['modal_hint'] and parent()['blocked_by'] is None, 'unset GTK modal')
            activate(parent(), 'Luma GTK Modal')
            widget('entry')
            ev('type', '--clearmodifiers', 'released')
            wait(lambda: client()['text'] == 'released', 'parent after unset')
            if args.backend == 'x11':
                xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
                xid = subprocess.check_output(['xdotool', 'search', '--all', '--pid', str(fixture.pid), '--name',
                    '^Luma GTK Modal Dialog$'], env=xenv, text=True).strip()
                assert len(xid.splitlines()) == 1
                def hint(action, value, slot=1):
                    subprocess.run(['/usr/bin/python3', str(ROOT / 'scripts/x11-modal-state.py'),
                        xid, action, '--slot', str(slot)], env=xenv, check=True)
                    wait(lambda: dialog()['modal_hint'] == value, 'EWMH ' + action)
                    property_text = subprocess.check_output(['xprop', '-id', xid, '_NET_WM_STATE'], env=xenv, text=True)
                    assert ('_NET_WM_STATE_MODAL' in property_text) == value, property_text
                hint('add', True, 2)
                assert not client()['modal'], 'GTK itself must not filter parent input in this check'
                activate(parent(), 'Luma GTK Modal Dialog'); widget('entry')
                ev('type', '--clearmodifiers', 'external')
                wait(lambda: client()['dialog_text'] == 'modalexternal', 'raw EWMH routes real keyboard input')
                assert client()['text'] == 'released'
                assert subprocess.check_output(['xdotool', 'getwindowfocus', 'getwindowname'],
                                               env=xenv, text=True).strip() == 'Luma GTK Modal Dialog'
                hint('toggle', False); activate(parent(), 'Luma GTK Modal')
                hint('toggle', True, 2); activate(parent(), 'Luma GTK Modal Dialog')
                hint('remove', False)
                hint('invalid', False)
                hint('toggle', True); hint('remove', False)
                record('raw EWMH add/remove/toggle, both slots and invalid action; X focus and input without GTK filtering')
            activate(parent(), 'Luma GTK Modal')
            previous_text = client()['dialog_text']
            command('modal', enabled=True)
            wait(lambda: dialog()['active'] and dialog()['modal_hint'], 'set GTK modal')
            ev('type', '--clearmodifiers', 'again')
            wait(lambda: client()['dialog_text'] == previous_text + 'again', 'dialog after modal set')
            record('live unset and set modal release and restore parent blocking')

            if args.check_gtk_parent_unset or args.backend == 'x11':
                log = run / 'fixture.log'
                offset = log.stat().st_size
                assert client()['dialog_transient_parent']
                command('parent', enabled=False)
                assert not client()['dialog_transient_parent'], 'GTK cleared its application-level parent'
                try:
                    wait(lambda: dialog()['parent'] is None, 'GTK parent unset')
                finally:
                    if args.backend == 'wayland':
                        with log.open('rb') as stream:
                            stream.seek(offset)
                            outbound = re.findall(rb'xdg_toplevel@\d+\.set_parent\([^\n]*\)', stream.read())
                        result['parent_unset'] = dict(gtk_parent=client()['dialog_transient_parent'],
                            compositor_parent=dialog()['parent'], parent_requests=[entry.decode() for entry in outbound])
                if args.backend == 'x11':
                    def group_leader(w):
                        value = subprocess.check_output(['xprop', '-id', str(w['x11_id']), 'WM_HINTS'],
                                                        env=xenv, text=True)
                        match = re.search(r'group leader:\s*(0x[0-9a-fA-F]+)', value)
                        return int(match[1], 16) if match else None

                    group = group_leader(dialog())
                    group_modal = bool(group and group == group_leader(parent()))
                    expected = 'Luma GTK Modal Dialog' if group_modal else 'Luma GTK Modal'
                    wait(lambda: parent()['blocked_by'] == (dialog()['id'] if group_modal else None),
                         'X11 group scope after GTK clears the explicit parent')
                    activate(parent(), expected)
                    record('live GTK parent unset follows the verified X11 window group',
                           group_modal=group_modal, group_leader=group)
                else:
                    assert any(request.endswith('.set_parent(nil)')
                               for request in result['parent_unset']['parent_requests'])
                    activate(parent(), 'Luma GTK Modal')
                    assert parent()['blocked_by'] is None
                    command('prepare_parent')
                    independent = wait(lambda: (w := window('Luma GTK Independent')) and w['visible'] and w,
                                       'second GTK window is visible on the same connection')
                    activate(independent, 'Luma GTK Independent')
                    assert dialog()['parent'] is None
                    command('hide')
                    wait(lambda: not dialog(), 'detached GTK dialog withdraws')
                    command('show')
                    detached = wait(dialog, 'detached GTK dialog remaps')
                    assert detached['parent'] is None and parent()['blocked_by'] is None
                    activate(independent, 'Luma GTK Independent')
                    assert dialog()['parent'] is None
                    command('close_independent')
                    record('a native parent clear reaches Wayland and survives same-client focus and remapping')
                command('parent', enabled=True)
                wait(lambda: dialog()['parent'] == parent()['id'], 'GTK parent restored')
                activate(parent(), 'Luma GTK Modal Dialog')
                record('live GtkWindow parent unset and restoration')
            if not args.check_gtk_parent_unset:
                command('prepare_parent')
                wait(lambda: window('Luma GTK Independent'), 'replacement parent has committed a buffer')
                command('replace_parent')
                wait(lambda: (w := window('Luma GTK Independent')) and dialog()['parent'] == w['id'],
                     'GTK parent replacement')
                activate(parent(), 'Luma GTK Modal')
                assert parent()['blocked_by'] is None
                activate(window('Luma GTK Independent'), 'Luma GTK Modal Dialog')
                command('parent', enabled=True)
                wait(lambda: dialog()['parent'] == parent()['id'], 'GTK parent restored')
                activate(parent(), 'Luma GTK Modal Dialog')
                command('close_independent')
                record('live GTK parent replacement moves blocking to the new parent and back')

            if args.nested_parent:
                def middle():
                    return window('Luma GTK Independent')

                command('close')
                wait(lambda: not dialog(), 'the earlier modal session has closed')
                command('prepare_parent', nested=True)
                middle_id = wait(lambda: (w := middle()) and w['parent'] == parent()['id'] and w['modal_hint']
                                 and w['id'], 'the middle GTK3 modal maps against the original root')
                command('open', nested=True)
                child_id = wait(lambda: (w := dialog()) and w['id'], 'the newest GTK3 modal maps')
                wait(lambda: dialog()['parent'] == middle_id and parent()['blocked_by'] == child_id,
                     'the GTK3 dialog blocks the root through the middle window')
                activate(parent(), 'Luma GTK Modal Dialog')
                before = client()['dialog_text']
                ev('type', '--clearmodifiers', 'nested')
                wait(lambda: client()['dialog_text'] == before+'nested', 'the nested child receives real input')
                record('GTK3 activation follows the three-level modal chain to its original child')

                log = run/'fixture.log'
                offset = log.stat().st_size
                command('hide_independent')
                wait(lambda: not middle() and dialog()['parent'] == parent()['id']
                     and parent()['blocked_by'] == child_id, 'the child inherits the visible ancestor after hide')
                try:
                    command('unrealize_independent')
                    wait(lambda: dialog()['id'] == child_id and dialog()['parent'] == parent()['id']
                         and parent()['blocked_by'] == child_id, 'unrealizing the middle preserves the inherited parent')
                    activate(parent(), 'Luma GTK Modal Dialog')
                    ev('type', '--clearmodifiers', 'visible')
                    wait(lambda: client()['dialog_text'] == before+'nestedvisible',
                         'the inherited child still receives the actual keyboard')
                    assert dialog()['parent'] == parent()['id'] and parent()['blocked_by'] == child_id
                finally:
                    with log.open('rb') as stream:
                        stream.seek(offset)
                        outbound = re.findall(rb'xdg_toplevel@\d+\.set_parent\([^\n]*\)', stream.read())
                    result['nested_parent'] = dict(root=parent()['id'], middle=middle_id, child=child_id,
                                                   compositor_parent=dialog()['parent'], blocked_by=parent()['blocked_by'],
                                                   parent_requests=[entry.decode() for entry in outbound])
                record('hiding and unrealizing the middle preserve modal blocking and the original child input')

                offset = log.stat().st_size
                command('parent', enabled=False)
                wait(lambda: dialog()['parent'] is None and parent()['blocked_by'] is None,
                     'an explicit GTK parent clear still releases the inherited modal')
                with log.open('rb') as stream:
                    stream.seek(offset)
                    requests = re.findall(rb'xdg_toplevel@\d+\.set_parent\([^\n]*\)', stream.read())
                assert any(request.endswith(b'.set_parent(nil)') for request in requests)
                result['nested_parent']['explicit_clear_requests'] = [request.decode() for request in requests]
                activate(parent(), 'Luma GTK Modal')
                before = client()['text']
                ev('type', '--clearmodifiers', 'unblocked')
                wait(lambda: client()['text'] == before+'unblocked', 'the root receives real input after explicit clear')
                command('close_independent')
                command('parent', enabled=True)
                wait(lambda: dialog()['parent'] == parent()['id'] and parent()['blocked_by'] == child_id,
                     'the remaining modal is explicitly bound to the root')
                record('an explicit clear and rebind still work after the former parent is gone')

            command('hide')
            wait(lambda: not dialog(), 'GTK dialog unmapped')
            activate(parent(), 'Luma GTK Modal')
            assert parent()['blocked_by'] is None
            command('show')
            def remapped_modal():
                child = dialog()
                return (child and child['active'] and child['modal_hint']
                        and child['parent'] == parent()['id'] and parent()['blocked_by'] == child['id'])

            wait(remapped_modal, 'GTK dialog remapped and restored parent blocking')
            activate(parent(), 'Luma GTK Modal Dialog')
            command('close')
            wait(lambda: not dialog() and parent()['active'], 'GTK parent after close')
            record('GTK surface release, hidden dialog remap and destruction restore parent focus')

            start = parent()
            # GTK's CSD resize input border sits just outside the xdg geometry.
            edge = -2 if args.backend == 'x11' else 2
            sx, sy = start['x'] + start['width'] + edge, start['y'] + start['height'] + edge
            # End beyond the Notes window's alignment range to measure free resizing.
            dx, dy = 80, 112
            ev('mousemove', sx, sy, 'mousedown', 1, 'sleep', .15, 'mousemove', sx + dx, sy + dy,
               'sleep', .2, 'mouseup', 1)
            wait(lambda: parent()['width'] == start['width'] + dx and parent()['height'] == start['height'] + dy,
                 'native GTK CSD resize')
            record('GTK native CSD resize remains functional', before=[start['width'], start['height']],
                   after=[parent()['width'], parent()['height']])

            if args.backend == 'wayland':
                configure_output(1280, 800, 2)
                wait(lambda: parent()['buffer']['scale'] == 2, 'GTK parent commits at the new scale')
                command('geometry')
                open_dialog(2)
                wait(lambda: dialog()['buffer']['scale'] == 2, 'GTK native 2x buffer')
                activate(parent(), 'Luma GTK Modal Dialog')
                ev('type', '--clearmodifiers', 'hidpi')
                wait(lambda: client()['dialog_text'] == 'hidpi', '2x modal text')
                time.sleep(.25)
                capture(session['display'], session['xauthority'], run / 'gtk-modal-2x.png', session['host_window'])
                command('close')
                wait(lambda: not dialog() and parent()['active'], '2x parent restoration')
                record('2x GTK modal buffer, real input and close restoration')
            result['windows'] = windows()
            if args.backend == 'x11':
                capture(session['display'], session['xauthority'], run / 'x11-modal-restored.png', session['host_window'])
                from x11_minimize_checks import check_minimize
                check_minimize(control, session, run, command, client, ev, record)
                result['windows'] = windows()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error) or type(error).__name__, traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_windows'] = control.state()['state']['windows']
                capture(session['display'], session['xauthority'], run / 'failure.png', session['host_window'])
            except Exception as failure_error:
                result['failure_capture_error'] = str(failure_error)
    finally:
        if fixture and fixture.poll() is None:
            fixture.terminate(); fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            result['cleanup'] = process.returncode == 0 and [path_identity(path) for path in references] == identities and (
                not Path(session['runtime']).exists() and not (run / 'remote-url').exists()) and all(
                not Path(f'/proc/{pid}').exists() for pid in [session['session_pid'], session['compositor_pid'],
                session['shell_pid'], session['demo_pid'], *session['remote_pids'], *([fixture.pid] if fixture else []),
                *[session[key] for key in ('x11_pid', 'xwayland_pid') if session.get(key)]])
            result['passed'] = result.get('passed', False) and result['cleanup']
        if bundle and result.get('passed'):
            assert releases.validate(bundle_name)[1] == bundle
            result['installed_bundle']['sealed_after_run'] = True
        files = [*sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')), Path(__file__),
                 ROOT / 'tests/clients/gtk_probe.py', ROOT / 'tests/clients/gtk_modal_probe.py', ROOT / 'protocols/gtk-shell.xml',
                 ROOT / 'dependencies/smithay/source.json', ROOT / 'dependencies/smithay/0001-x11-modal-state.patch',
                 ROOT / 'scripts/x11-modal-state.py', ROOT / 'scripts/x11_minimize_checks.py', ROOT / 'scripts/x11_layout_checks.py',
                 ROOT / 'scripts/validation_dock.py', ROOT / 'scripts/validation_remote.py',
                 ROOT / 'scripts/run-session.py', ROOT / 'scripts/gtk3_runtime.py',
                 *sorted((ROOT / 'dependencies/gtk3').glob('*')),
                 ROOT / 'shell/main.py', ROOT / 'shell/Shell.qml', ROOT / 'shell/Probe.qml',
                 ROOT / 'shell/window_actions.py',
                 *sorted((ROOT / 'dependencies/smithay').glob('*.patch'))]
        bootstrap = ROOT / 'scripts/bootstrap-gtk3.sh'
        if bootstrap.is_file():
            files.append(bootstrap)
        result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'GTK modal validation or cleanup failed'))


if __name__ == '__main__':
    main()
