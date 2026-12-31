#!/usr/bin/env python3
"""Exercise native Qt modal relations through real Wayland and XTest input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import socket
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from qt_runtime import BUILD_INPUTS, PREFIX_ENV, prepare
from remote_measurement import check_capture
from validation import session_python, source_digests, upstream_qt_mappings, verification_root, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]


def live_parent_wire(wire):
    """Read requests for the three live roles, ignoring any recycled object IDs."""
    roles = {}
    for name in ('parent', 'other', 'live-parent'):
        role, = set(re.findall(r'(xdg_toplevel[@#]\d+)\.set_title\("Luma Modal ' + name + r'"\)', wire))
        roles[name] = role
    assert len(set(roles.values())) == len(roles), roles

    def parents(name):
        role = roles[name]
        # The initial set_parent precedes set_title. A new role with the same
        # object ID must not contribute a clear or a change to this one.
        before, title, after = wire.partition(f'{role}.set_title("Luma Modal {name}")')
        lifetime = before.rpartition(f'{role}.destroy()')[2] + title + after.partition(f'{role}.destroy()')[0]
        return re.findall(re.escape(role) + r'\.set_parent\(([^)]+)\)', lifetime)

    return dict(roles=roles, changes=parents('live-parent'), other_changes=parents('other'))


def check_live_parent(wire):
    roles = wire['roles']
    assert wire['changes'] == [roles['parent'], 'nil', roles['other']], wire
    assert roles['live-parent'] not in wire['other_changes'], wire


def probe_environment(prepare_qt, base, session, run, home, mode, live):
    common = dict(XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                  DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], QT_QPA_PLATFORM='wayland',
                  QT_WAYLAND_DISABLE_WINDOWDECORATION='1', QT_IM_MODULE='none', LUMA_MODAL_LOG=str(run/'modal.json'))
    if live or mode == 'upstream':
        # Both sides of the comparison use the same isolated home and clean
        # environment. Only the Luma selection may inherit a project prefix.
        home.mkdir(mode=0o700)
        common.update(PATH=os.defpath, LANG='C.UTF-8', HOME=str(home), PYTHONDONTWRITEBYTECODE='1')
        base = {PREFIX_ENV: base[PREFIX_ENV]} if PREFIX_ENV in base else {}
    environment, project = prepare_qt(dict(base, **common), 'luma')
    assert project['build_manifest_sha256'] == session['qt_build']['build_manifest_sha256']
    probe = project
    if mode == 'upstream':
        environment, probe = prepare_qt(common, 'upstream')
    if live:
        environment['WAYLAND_DEBUG'] = 'client'
    return environment, project, probe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true', help='drive the same modal matrix through an actual authenticated RFB lease')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--live-parent', action='store_true', help='change the transient parent of an already displayed Qt dialog')
    parser.add_argument('--probe-qt', choices=('luma', 'upstream'), default='luma',
                        help='switch only the ordinary Qt Widgets probe to the selected runtime')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'VERSION'))
    args = parser.parse_args()
    product_root, bundle = ROOT, None
    prepare_qt, launch_env, profile = prepare, None, args.profile
    if args.installed_bundle:
        from releasectl import Releases, bundle_environment

        store, version = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(version)
        qt_runtime = runpy.run_path(str(product_root/'scripts/qt_runtime.py'))
        prepare_qt = qt_runtime['prepare']
        launch_env = bundle_environment()
        profile = bundle['profile']
        release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
    run = verification_root(ROOT) / f"modal-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'Qt 6.11.3 xdg-dialog parent-scoped modality; software winit',
              'gpu_validation': False, 'input_mode': 'RFB' if args.remote_input else 'native XTEST',
              'live_parent': args.live_parent, 'probe_qt': args.probe_qt, 'checks': []}
    drivers = ['scripts/verify-modal.py', 'scripts/capture.py', 'scripts/validation_dock.py',
               'scripts/validation_remote.py', 'scripts/verify-remote-input-integration.py',
               'scripts/remote_measurement.py', 'scripts/control_client.py', 'scripts/validation.py',
               'scripts/validation_shell_supervision.py']
    if bundle:
        drivers.extend(('scripts/releasectl.py', 'scripts/verify-release-bundle.py'))
    runtime = ['tests/clients/modal_probe.py', 'tests/clients/qt_bootstrap.py', 'scripts/application_service.py',
               'scripts/run-session.py', 'scripts/run-session.sh', 'scripts/env.sh', 'shell/Shell.qml',
               *(qt_runtime['BUILD_INPUTS'] if bundle else BUILD_INPUTS)]
    for pattern in ('crates/luma-compositor/src/**/*.rs', 'shell/*.py'):
        runtime.extend(str(path.relative_to(product_root)) for path in sorted(product_root.glob(pattern)))

    def digests():
        return source_digests(ROOT, product_root, drivers=drivers, runtime=runtime)

    result['source_sha256'] = digests()
    if bundle:
        result['installed_bundle'] = dict(name=version, commit=bundle['commit'], profile=profile)
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    process = fixture = session = remote = None
    try:
        private = run.with_name(run.name+'-source')
        gate = private/'owner-gate'
        gate.mkdir(parents=True)
        wrapper = private/'hold-owner-request.py'
        wrapper.write_text(f'''
import json, runpy, sys, time
from pathlib import Path

sys.path.insert(0, {str(product_root/'scripts')!r})
from application_service import ApplicationService

gate = Path({str(gate)!r})
original = ApplicationService.worker_request

def request(self, command, **values):
    arm = gate/'arm'
    if command == 'worker_bind_native_window_owner' and arm.exists() and arm.read_text() == str(values['pid']):
        arm.unlink()
        waiting = gate/'waiting.tmp'
        waiting.write_text(json.dumps(values))
        waiting.replace(gate/'waiting.json')
        deadline = time.monotonic() + 6
        while not (gate/'release').exists() and time.monotonic() < deadline:
            time.sleep(.005)
        if not (gate/'release').exists():
            raise RuntimeError('Native owner test did not release its original request')
    return original(self, command, **values)

ApplicationService.worker_request = request
runpy.run_path({str(product_root/'scripts/run-session.py')!r}, run_name='__main__')
''')
        result['owner_gate_sha256'] = hashlib.sha256(wrapper.read_bytes()).hexdigest()
        flags = ['--profile', profile, *(['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400'])]
        if bundle and args.remote_input:
            if bundle['remote'].get('capture') == 'stock':
                flags.append('--remote-stock-capture')
            else:
                flags += ['--remote-exporter-build', str(product_root/'.local/remote-exporter')]
        process = subprocess.Popen(['bash','-c','source "$1"; shift; cd "$LUMA_ROOT"; exec "$@"',
                                    'modal-owner-test', str(product_root/'scripts/env.sh'), session_python(product_root),
                                    str(wrapper),
                                    '--with-demo', *flags, '--output-dir', str(run)],
                                   env=launch_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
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
        if bundle:
            release_checks['verify_compositor'](session, product_root, bundle)
        if args.remote_input:
            result['capture'] = check_capture(session, 'x11', product_root, bundle)
        environment, result['qt_build'], probe = probe_environment(
            prepare_qt, launch_env or os.environ, session, run, private/'home', args.probe_qt, args.live_parent)
        if args.probe_qt == 'upstream':
            result['probe_build'] = probe
            libraries, = product_root.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
            assert Path(environment['LD_LIBRARY_PATH']).resolve() == libraries.resolve()
        command_line = [str(product_root / '.local/venv/bin/python'), str(product_root / 'tests/clients/modal_probe.py')]
        with (run / 'fixture.log').open('wb') as log:
            fixture = subprocess.Popen(command_line,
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
            wait(lambda: presented_shell(control, run), 'the registered Shell and Dock have presented')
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
            def admitted(name):
                return wait(lambda: w if (w := window(name)) and w['visible'] else None,
                            'visible after owner admission: ' + name)
            def create(name, parent=None, modal=False, size=None, *, held=False):
                command('create', name=name, parent=parent, modal=modal, size=size or [320, 180])
                return wait(lambda: window(name), 'mapped ' + name) if held else admitted(name)
            def create_before_admission(name, foreground, during_hold=None):
                # Hold the worker's original request before it leaves the
                # isolated session process. The compositor keeps running.
                for file in ('release', 'waiting.json'):
                    (gate/file).unlink(missing_ok=True)
                (gate/'arm').write_text(str(fixture.pid))
                try:
                    modal = create(name, 'parent', True, held=True)
                    waiting = gate/'waiting.json'
                    wait(waiting.is_file, 'original native owner request held', 4)
                    owner = json.loads(waiting.read_text())
                    assert (owner['window'], owner['client_generation'], owner['pid']) == (
                        str(modal['id']), modal['client_generation'], fixture.pid)
                    assert active(foreground) and window('parent')['blocked_by'] is None
                    assert window(name)['mapped'] and not window(name)['visible']
                    before = dict(window=modal['id'], client_generation=modal['client_generation'],
                                  foreground=window(foreground)['id'])
                    if during_hold is not None:
                        during_hold()
                    return before
                finally:
                    (gate/'release').touch()
            def destroy(name):
                command('destroy', name=name)
                wait(lambda: not window(name), 'destroyed ' + name)

            admitted('parent')
            maps = Path(f'/proc/{fixture.pid}/maps').read_text()
            if args.probe_qt == 'upstream':
                argv = Path(f'/proc/{fixture.pid}/cmdline').read_bytes().split(b'\0')
                assert argv[:2] == list(map(os.fsencode, command_line))
                assert 'libluma-gui-notify.so' not in maps
                result['actual_mappings'] = upstream_qt_mappings(fixture.pid, libraries)
            else:
                assert all(result['qt_build'][name] in maps for name in ('gui_library', 'receipt_library', 'xdg_shell_plugin'))
                if bundle:
                    release_checks['verify_qt'](fixture.pid, product_root, 'tests/clients/modal_probe.py')
            if bundle:
                record('the actual Qt fixture and compositor come from the sealed installation')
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
            held = create_before_admission('dialog', 'parent')
            wait(lambda: active('dialog'), 'initial modal focus')
            dialog = window('dialog')
            assert dialog['parent'] == window('parent')['id'] and dialog['modal_hint']
            record('admitting a previously hidden modal redirects the current parent focus to the original child',
                   before=held, focused=dialog['id'])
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

            tool = create('tool', 'parent', False)
            assert not window('tool')['modal_hint'] and window('parent')['blocked_by'] is None
            activate('parent')
            widget('parent', 'entry')
            ev('type', '--clearmodifiers', 'nonmodal')
            text('parent', 'nonmodal')

            parent_id, tool_id = window('parent')['id'], tool['id']

            def switcher():
                return control.state()['state']['switcher']

            def open_switcher(key):
                ev('key', key)
                return wait(lambda: model if (model := switcher())['active'] and model['keyboard'] else None,
                            'the real keyboard shortcut opens the switcher')

            def names(model):
                return {entry['window']: entry['name'] for entry in model['entries']}

            activate('tool')
            activate('parent')
            ev('keydown', 'Super_L')
            try:
                preview = open_switcher('grave')
                result['nonmodal_switcher'] = {'window_preview': preview}
                rows = names(preview)
                assert rows.get(parent_id) == 'Luma Modal parent' and rows.get(tool_id) == 'Luma Modal tool', rows
                assert preview['mode'] == 'windows' and preview['selected'] == tool_id and active('parent'), preview
            finally:
                ev('keyup', 'Super_L')
            wait(lambda: active('tool') and client()['windows']['tool']['active'], 'the keyboard activates the tool window')
            ev('type', '--clearmodifiers', 'selected tool')
            text('tool', 'selected tool')
            text('parent', 'nonmodal')
            record('same-application cycling names and focuses the non-modal transient independently of its parent')

            ev('keydown', 'Super_L')
            try:
                app_preview = open_switcher('Tab')
                app_id = next(entry['application'] for entry in preview['entries'] if entry['window'] == tool_id)
                assert app_preview['mode'] == 'applications' and sum(
                    entry['application'] == app_id for entry in app_preview['entries']) == 1, app_preview
                ev('key', 'Escape')
            finally:
                ev('keyup', 'Super_L')
            assert active('tool')
            record('application cycling still groups the tool and its parent into one entry')

            tool_modal = create('tool-modal', 'tool', True, [240, 140])
            wait(lambda: active('tool-modal') and window('tool')['blocked_by'] == tool_modal['id'],
                 'the attached modal takes the tool focus')
            ev('keydown', 'Super_L')
            try:
                modal_origin = open_switcher('grave')
                assert modal_origin['selected'] == parent_id and tool_modal['id'] not in names(modal_origin), modal_origin
            finally:
                ev('keyup', 'Super_L')
            wait(lambda: active('parent'), 'the most recent modal represents its tool when cycling away')
            ev('keydown', 'Super_L')
            try:
                modal_preview = open_switcher('grave')
                result['nonmodal_switcher']['modal_preview'] = modal_preview
                assert {parent_id, tool_id} <= names(modal_preview).keys() and tool_modal['id'] not in names(modal_preview)
                assert modal_preview['selected'] == tool_id and active('parent'), modal_preview
            finally:
                ev('keyup', 'Super_L')
            wait(lambda: active('tool-modal'), 'selecting the tool follows the actual modal focus route')
            ev('type', '--clearmodifiers', 'selected modal')
            text('tool-modal', 'selected modal')
            text('tool', 'selected tool')
            record('the tool modal contributes recency to the tool entry and receives confirmed input')
            destroy('tool-modal')
            activate('parent')
            ev('keydown', 'Super_L')
            try:
                closing_preview = open_switcher('grave')
                assert closing_preview['selected'] == tool_id and active('parent'), closing_preview
                destroy('tool')
                # A withdrawn selection cancels the round. Do not send Escape,
                # which would hide a stale confirmation on the Super release.
                retired = wait(lambda: model if not (model := switcher())['active'] else None,
                               'withdrawing the selected tool cancels the preview')
                assert retired['generation'] == closing_preview['generation']
                assert retired['selected'] is None and not retired['entries'] and active('parent')
                result['nonmodal_switcher'].update(closing_preview=closing_preview, retired=retired)
            finally:
                ev('keyup', 'Super_L')
            assert not switcher()['active'] and active('parent') and client()['windows']['parent']['active']
            ev('type', '--clearmodifiers', ' after withdrawal')
            text('parent', 'nonmodal after withdrawal')
            record('withdrawing the selected tool cancels the round and Super release keeps input on its parent')

            if args.live_parent:
                dialog = create('live-parent', 'parent', True)
                activate('parent', 'live-parent')
                command('parent', name='live-parent', parent=None)
                wait(lambda: window('live-parent')['parent'] is None and window('parent')['blocked_by'] is None,
                     'Qt clears the mapped dialog parent and releases its former parent')
                activate('parent')
                widget('parent', 'entry')
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', 'parent released')
                text('parent', 'parent released')
                assert window('live-parent')['id'] == dialog['id'] and window('live-parent')['modal_hint']
                record('clearing a live Qt transient leaves the dialog mapped and the original parent editable')

                command('parent', name='live-parent', parent='other')
                wait(lambda: window('live-parent')['parent'] == window('other')['id']
                     and window('other')['blocked_by'] == dialog['id'], 'the other mapped Qt window becomes the parent')
                assert active('parent') and window('parent')['blocked_by'] is None
                activate('other', 'live-parent')
                ev('type', '--clearmodifiers', 'new parent')
                text('live-parent', 'new parent')
                assert window('live-parent')['id'] == dialog['id']
                command('parent', name='other', parent='live-parent')
                assert window('other')['parent'] is None and window('other')['blocked_by'] == dialog['id']
                result['live_parent_wire'] = live_parent_wire((run / 'fixture.log').read_text())
                check_live_parent(result['live_parent_wire'])
                destroy('live-parent')
                wait(lambda: active('other'), 'destroy restores focus to the new parent')
                widget('other', 'entry')
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', 'new parent restored')
                text('other', 'new parent restored')
                record('reparenting live Qt modality updates the original role and restores input to the new root on close',
                       wire_parents=result['live_parent_wire']['changes'])

            activate('other')
            held = create_before_admission('background', 'other')
            wait(lambda: window('background')['visible'] and window('parent')['blocked_by'] == held['window'],
                 'background modal admitted and blocks only its parent')
            assert active('other')
            ordered = [w['id'] for w in windows()]
            assert ordered.index(window('background')['id']) < ordered.index(window('other')['id'])
            activate('parent', 'background')
            destroy('background')
            wait(lambda: active('parent'), 'background modal closes')
            record('background modal preserves foreground focus and stacking until explicit activation', before=held)

            def borrow_dock():
                ev('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
                wait(lambda: (current := control.state()['state']['dock_keyboard'])['active']
                     and current['return_window'] == window('parent')['id'], 'Dock receives the original focus', 4)

            held = create_before_admission('dock', 'parent', borrow_dock)
            wait(lambda: window('dock')['visible'] and window('parent')['blocked_by'] == held['window'],
                 'modal admitted while Dock owns the keyboard')
            assert control.state()['state']['dock_keyboard']['active'] and not active('dock')
            ev('key', 'Escape')
            wait(lambda: active('dock'), 'Dock return resolves to the newly admitted modal')
            destroy('dock')
            wait(lambda: active('parent'), 'Dock-test modal closes back to its parent')
            record('late modal admission preserves an intervening Dock focus choice and redirects its return', before=held)

            create('hidden', 'parent', True)
            command('hide', name='hidden')
            wait(lambda: not window('hidden'), 'hidden dialog unmapped')
            activate('parent')
            assert window('parent')['blocked_by'] is None
            command('show', name='hidden')
            admitted('hidden')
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
                wait(lambda: active('scaled') and
                     window('scaled')['buffer']['width'] == round(window('scaled')['width'] * scale),
                     'scaled modal admission, focus and client buffer')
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
            input_text = run / 'input.txt'
            wait(lambda: input_text.is_file() and input_text.read_text() == 'survived', 'surviving app input')
            record('modal client crash removes its relations and another application accepts real input')
            result['final_windows'] = windows()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if args.live_parent and fixture and 'live_parent_wire' not in result:
            try:
                result['live_parent_wire'] = live_parent_wire((run / 'fixture.log').read_text())
            except (AssertionError, OSError, ValueError) as wire_error:
                result['wire_observation_error'] = repr(wire_error)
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
        result['sources_unchanged'] = digests() == result['source_sha256']
        result['passed'] = result.get('passed', False) and result['sources_unchanged']
        if bundle:
            try:
                sealed = releases.validate(version) == (product_root, bundle)
            except (OSError, ValueError):
                sealed = False
            result['installed_bundle']['sealed_after_run'] = sealed
            result['passed'] = result['passed'] and sealed
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'modal validation or cleanup failed'))


if __name__ == '__main__':
    main()
