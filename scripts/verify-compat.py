#!/usr/bin/env python3
"""Cross-toolkit input and clipboard through native XTest or authenticated RFB."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, pin_paths, verifier_session_env, wait, x11_display_paths
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--native-only', action='store_true')
parser.add_argument('--with-ime', action='store_true')
parser.add_argument('--remote-input', action='store_true', help='drive actual client windows over the authenticated RFB connection')
parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
parser.add_argument('--gtk-paste-rounds', type=int, default=1,
                    help='repeat GTK to Chromium clipboard transfer with a new value each round')
parser.add_argument('--gtk-paste-trace', action='store_true',
                    help='verify protocol and DOM evidence for each GTK paste, ending with Chinese when IME is on')
parser.add_argument('--gtk-paste-during-preedit', action='store_true',
                    help='paste the last selection into an active Chromium Pinyin composition')
parser.add_argument('--gtk-paste-output-cycle', action='store_true',
                    help='change the live output scale between each GTK copy and Chromium paste')
parser.add_argument('--gtk-paste-reconnect', action='store_true',
                    help='reconnect RFB with Control held after Chromium takes focus and before each paste')
parser.add_argument('--gtk-paste-source-delay-ms', type=int, default=0,
                    help='hold GTK stopped for this long after Chromium requests clipboard data')
parser.add_argument('--gtk-paste-source-exit', action='store_true',
                    help='after the compatibility checks, exit GTK during a pending Chromium paste')
parser.add_argument('--gtk-copy-by-menu', action='store_true',
                    help='use the native GTK entry Copy menu item in the GTK source-exit check')
parser.add_argument('--require-gtk-paste-snapshot', action='store_true',
                    help='require a completed clipboard snapshot in the GTK source-exit check')
parser.add_argument('--require-retained-gtk-copy', action='store_true',
                    help='require a second successful paste after the prepared GTK source exits')
parser.add_argument('--clipboard-retire-before-eof', action='store_true',
                    help='retire the Wayland offer while its pending Chromium paste pipe remains open')
parser.add_argument('--uncached-source-marker', action='store_true',
                    help='mark the direct-transfer control as sensitive to keep it outside clipboard preflight')
parser.add_argument('--require-clipboard-paste-guard', action='store_true',
                    help='verify Chromium keyboard protection during acquisition and after selection loss')
parser.add_argument('--require-uncached-paste-preservation', action='store_true',
                    help='fail if an already requested uncached paste erases the selected text')
parser.add_argument('--gtk-copy-on-switch', action='store_true',
                    help='finish a GTK copy or cut after focus switches to Chromium')
args = parser.parse_args()
if args.gtk_paste_rounds < 1:
    parser.error('--gtk-paste-rounds must be positive')
if args.gtk_paste_during_preedit and not (args.with_ime and args.gtk_paste_trace):
    parser.error('--gtk-paste-during-preedit requires --with-ime and --gtk-paste-trace')
if args.gtk_paste_output_cycle and not args.gtk_paste_trace:
    parser.error('--gtk-paste-output-cycle requires --gtk-paste-trace')
if args.gtk_paste_reconnect and not (args.remote_input and args.gtk_paste_trace):
    parser.error('--gtk-paste-reconnect requires --remote-input and --gtk-paste-trace')
if not 0 <= args.gtk_paste_source_delay_ms <= 5000:
    parser.error('--gtk-paste-source-delay-ms must be in 0..5000')
if args.gtk_paste_source_delay_ms and not args.gtk_paste_trace:
    parser.error('--gtk-paste-source-delay-ms requires --gtk-paste-trace')
if args.gtk_paste_source_exit and not args.gtk_paste_trace:
    parser.error('--gtk-paste-source-exit requires --gtk-paste-trace')
if args.gtk_copy_by_menu and not args.gtk_paste_source_exit:
    parser.error('--gtk-copy-by-menu requires --gtk-paste-source-exit')
if args.require_gtk_paste_snapshot and not args.gtk_paste_source_exit:
    parser.error('--require-gtk-paste-snapshot requires --gtk-paste-source-exit')
if args.require_retained_gtk_copy and not args.require_gtk_paste_snapshot:
    parser.error('--require-retained-gtk-copy requires --require-gtk-paste-snapshot')
if args.clipboard_retire_before_eof and (not args.gtk_paste_trace or args.gtk_paste_source_exit):
    parser.error('--clipboard-retire-before-eof requires --gtk-paste-trace and its own clipboard session')
if args.uncached_source_marker and not args.clipboard_retire_before_eof:
    parser.error('--uncached-source-marker requires --clipboard-retire-before-eof')
if args.require_clipboard_paste_guard and not args.clipboard_retire_before_eof:
    parser.error('--require-clipboard-paste-guard requires --clipboard-retire-before-eof')
if args.require_uncached_paste_preservation and not args.clipboard_retire_before_eof:
    parser.error('--require-uncached-paste-preservation requires --clipboard-retire-before-eof')
if args.gtk_copy_on_switch and not args.gtk_paste_trace:
    parser.error('--gtk-copy-on-switch requires --gtk-paste-trace')
kind = 'compat-rfb' if args.remote_input else 'compat'
run = ROOT / '.local/verification' / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
result = {'scope': 'One isolated software output; GTK 3, Qt Quick and sandboxed Chromium',
          'input': 'authenticated RFB' if args.remote_input else 'native XTEST', 'checks': [],
          'gtk_paste_rounds': args.gtk_paste_rounds,
          'gtk_paste_during_preedit': args.gtk_paste_during_preedit,
          'gtk_paste_output_cycle': args.gtk_paste_output_cycle,
          'gtk_paste_reconnect': args.gtk_paste_reconnect,
          'gtk_paste_source_delay_ms': args.gtk_paste_source_delay_ms,
          'gtk_copy_on_switch': args.gtk_copy_on_switch,
          'verifier_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
product, bundle = ROOT, None
launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
if args.installed_bundle:
    store, name = args.installed_bundle
    releases = Releases(Path(store))
    product, bundle = releases.validate(name)
    launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store',
                str(releases.store), 'launch', '--bundle', name, '--']
    result['installed_bundle'] = dict(name=name, commit=bundle['commit'], profile=bundle['profile'])

flags = ['--with-demo', '--with-gtk', '--with-chromium']
if args.with_ime:
    flags += ['--with-ime']
if not args.native_only:
    flags += ['--with-x11']
if args.remote_input:
    flags += ['--with-remote']
elif args.gtk_paste_output_cycle:
    flags += ['--max-output-size', '3200x2400']
environment = os.environ.copy()
if args.gtk_paste_trace:
    environment.update(LUMA_CHROMIUM_INPUT_TRACE='1', LUMA_CLIENT_WAYLAND_DEBUG='client')
process = subprocess.Popen([*launcher, *flags, '--output-dir', str(run)], cwd=ROOT, env=verifier_session_env(environment),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
session = None
remote = None
display_pins = ExitStack()
displays = {}
paste_progress = None


def trace_lines(client, offset):
    path = run/f'{client}.log'
    with path.open('rb') as handle:
        end = handle.seek(0, os.SEEK_END)
        handle.seek(max(offset, end-256*1024))
        return handle.read(end-handle.tell()).decode(errors='replace').splitlines()


SET_SELECTION = re.compile(r'\.set_selection\(wl_data_source([@#]\d+),')
RECEIVE_SELECTION = re.compile(r'wl_data_offer([@#]\d+)\.receive\("([^"]+)"')
CHROME_SELECTION = re.compile(r'wl_data_device[@#]\d+\.selection\((wl_data_offer[@#]\d+|nil)\)')
DECODER = json.JSONDecoder()


def dom_event(line):
    _, marker, data = line.partition('LUMA_PROBE_INPUT ')
    if marker:
        try:
            event, _ = DECODER.raw_decode(data)
        except ValueError:
            return None  # The browser may still be appending the final log line.
        return event


def paste_trace(offsets, text):
    gtk = '\n'.join(trace_lines('gtk', offsets['gtk']))
    chrome = trace_lines('chromium', offsets['chromium'])
    sources = SET_SELECTION.findall(gtk)
    if not sources:
        return None
    mimes = re.findall(r'wl_data_source'+re.escape(sources[-1])+r'\.send\("([^"]+)"', gtk)
    selected = None
    receive = None
    key = None
    for line in chrome:
        if 'wl_data_device' in line and '.selection(' in line:
            match = re.search(r'\.selection\(wl_data_offer([@#]\d+)\)', line)
            selected = match[1] if match else None
        request = RECEIVE_SELECTION.search(line)
        if request and request[1] == selected and request[2] in mimes:
            receive = request.groups()
        event = dom_event(line)
        if not event or event.get('target') != 'entry' or not event['entryFocused'] or not event['documentFocused']:
            continue
        if event['type']=='keydown' and event['code']=='KeyV':
            key = event
        if key and receive and event['type']=='input' and event.get('value')==text:
            return dict(source=sources[-1], offer=receive[0], mime=receive[1],
                        key_wall_ms=key['wallMs'], input_wall_ms=event['wallMs'])
    return None


def trace_on_failure(offsets):
    protocol = ('wl_keyboard', 'wl_data_source', 'wl_data_offer', '.selection(', '.set_title(')
    return {
        client: [line for line in trace_lines(client, offset)
                 if ('LUMA_PROBE_INPUT ' in line or any(event in line for event in protocol))][-48:]
        for client, offset in offsets.items()
    }


def resize_drag_delta(moved, state):
    # This tests free resizing. Stay beyond the 14 px alignment release
    # distance even if an intermediate motion snapped to a neighbor.
    area = state['outputs'][0]
    neighbors = [w.get('presentation') or w for w in state['windows']
                 if w['id'] != moved['id'] and w['visible'] and w['role'] == 'application']

    def delta(axis, size, minimum):
        end = moved[axis] + moved[size]
        edges = [edge for w in neighbors for edge in (w[axis], w[axis] + w[size])]
        for step in range(minimum, area[axis] + area[size] - end + 1):
            if all(abs(end + step - edge) > 14 for edge in edges):
                return step
        raise AssertionError(f'No clear X11 resize target on {axis} from {end}, neighboring edges {edges}')

    return delta('x', 'width', 80), delta('y', 'height', 40)


def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, flush=True)

try:
    def started():
        if process.poll() is not None:
            raise RuntimeError(f'Compatibility session exited during startup ({process.returncode})')
        return (run/'session.json').exists()

    wait(started, 'session startup', 40)
    session = json.loads((run / 'session.json').read_text())
    result['compositor_build'] = session['compositor_build']
    for display in (session['display'], session['xwayland_display']):
        if display:
            displays.update(display_pins.enter_context(pin_paths(x11_display_paths(display))))
    if bundle:
        binary = product/'target'/bundle['profile']/'luma-compositor'
        assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == binary
        assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
        with binary.open('rb') as f:
            assert result['compositor_build']['sha256'] == hashlib.file_digest(f, 'sha256').hexdigest()
        record('the installed compositor and Shell run from the selected bundle')

    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

    def ev(*values):
        if remote:
            remote.input(*values)
        else:
            subprocess.run(['xdotool', *map(str, values)], env=env, check=True, capture_output=True)

    def type_text(text, *, paced=False):
        delay = ['--delay', 20] if paced and not remote else []
        ev('type', '--clearmodifiers', *delay, text)

    def client_state(kind):
        path = run / f'{kind}-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    with ControlClient(session['runtime']) as control, ExitStack() as connection:
        if args.remote_input:
            remote = RemoteInput(session, run, control)

            def retire_remote():
                result['remote_terminal'] = remote.close(control)

            connection.callback(retire_remote)

        def capture_paste_failure(_error_type, error, _traceback):
            if error is None or not paste_progress:
                return
            result['gtk_paste_failure'] = paste_progress
            if not args.gtk_paste_trace:
                return
            try:
                paste_progress['trace'] = trace_on_failure(paste_progress['offsets'])
                paste_progress['active_windows'] = [w['id'] for w in control.state()['state']['windows'] if w['active']]
                metrics = control.request('metrics')
                paste_progress.update({key: metrics.get(key) for key in (
                    'clipboard_generation', 'ime_gate', 'keyboard_modifiers', 'keyboard_pressed_count',
                    'keyboard_forwarded_pressed_count')})
            except Exception as trace_error:
                paste_progress['snapshot_error'] = str(trace_error)

        connection.push(capture_paste_failure)

        def windows():
            return control.state()['state']['windows']

        def output():
            return control.state()['state']['outputs'][0]

        def configure_scale(initial, scale):
            width, height = initial['width'], initial['height']
            change = (remote.configure_output(width, height, scale) if remote else control.request(
                'configure_output', width=width, height=height, scale=scale))
            assert change['status'] == 'accepted', change
            current = wait(lambda: (out if (out := output())['presented_configuration_id'] == change['configuration_id']
                                    and out['scale'] == scale else None), 'the new output scale is presented')
            # Qt rounds positive half pixels up, e.g. 642 at 1.25x becomes 803.
            wait(lambda: any(w['shell_panel'] == 'dock' and w['visible'] and w['buffer']
                             and all(w['buffer'][axis] == int(w[axis] * scale + 0.5)
                                     for axis in ('width', 'height')) for w in windows()),
                 'the Dock presents the new buffer scale')
            return current

        def window(title):
            return next((w for w in windows() if w['title'] == title and w['buffer'] and w['width'] > 0), None)

        def activate(w, *, settle=False):
            action = activate_window(control, run, w['id'], ev, settle=settle)
            action['input'] = result['input']
            result.setdefault('dock_input', []).append(action)

        def copy_selection():
            generation = control.request('metrics')['clipboard_generation']
            ev('key', 'ctrl+a', 'ctrl+c')
            return wait(lambda: current if (current := control.request('metrics')['clipboard_generation']) > generation
                        else None, 'client owns clipboard')

        @contextmanager
        def stopped_gtk(source):
            assert source['pid'] == session['gtk_pid']
            source_stat = Path(f"/proc/{source['pid']}/stat")
            descriptor = os.pidfd_open(source['pid'])
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                wait(lambda: source_stat.read_text().rsplit(') ', 1)[1][0] == 'T', 'the owned GTK source is stopped')
                yield descriptor
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                os.close(descriptor)

        def copy_after_switch(gtk, chrome, shortcut, *, while_suspended=None):
            generation = control.request('metrics')['clipboard_generation']
            ev('key', 'ctrl+a')
            gtk_offset = (run/'gtk.log').stat().st_size
            with stopped_gtk(gtk):
                ev('key', shortcut)
                chromium_offset = (run/'chromium.log').stat().st_size
                activate(chrome)
                wait(lambda: any(CHROME_SELECTION.search(line) for line in trace_lines('chromium', chromium_offset)),
                     'Chromium receives the previous clipboard on focus')
                chromium_offset = (run/'chromium.log').stat().st_size
                assert control.request('metrics')['clipboard_generation'] == generation, 'GTK has not handled the copy'
                alternative = while_suspended() if while_suspended else None

            def published_request():
                trace = '\n'.join(trace_lines('gtk', gtk_offset))
                match = re.search(r'\.set_selection\((wl_data_source[@#]\d+), (\d+)\)', trace)
                return match.groups() if match else None

            source, serial = wait(published_request, 'GTK sends its selection request after the focus switch')
            if while_suspended:
                wait(lambda: any(f'{source}.cancelled()' in line for line in trace_lines('gtk', gtk_offset)),
                     'GTK learns that its background selection request was declined')
            return generation, int(serial), chromium_offset, alternative

        def paste_with_stopped_source(chrome_window, source, generation, gesture, text, *, exit_source=False):
            snapshot = paste_progress['delayed_source'] = {'requested_delay_ms': args.gtk_paste_source_delay_ms}
            sources = SET_SELECTION.findall('\n'.join(trace_lines('gtk', paste_progress['offsets']['gtk'])))
            assert sources, 'GTK advertises a clipboard source before suspension'
            source_send = f'wl_data_source{sources[-1]}.send('
            with stopped_gtk(source) as descriptor:
                gtk_offset = (run/'gtk.log').stat().st_size
                chromium_offset = (run/'chromium.log').stat().st_size
                gesture()

                def pending_requests():
                    chrome_log = '\n'.join(trace_lines('chromium', chromium_offset))
                    return [(offer, mime) for offer, mime in RECEIVE_SELECTION.findall(chrome_log)
                            if mime.startswith('text/')]

                wait(pending_requests, 'Chromium requests clipboard text while GTK is stopped')
                started = time.monotonic()
                time.sleep(args.gtk_paste_source_delay_ms / 1000)
                requests = pending_requests()
                snapshot.update(waited_ms=round((time.monotonic()-started)*1000), requests=requests)
                assert Path(f"/proc/{source['pid']}/stat").read_text().rsplit(') ', 1)[1][0] == 'T'
                assert not any(source_send in line for line in trace_lines('gtk', gtk_offset))
                if control.request('metrics').get('clipboard_snapshot_formats'):
                    pasted = wait(lambda: window('Luma Chromium | ' + text),
                                  'Chromium receives the copied text while GTK is stopped', 3)
                    assert pasted['id'] == chrome_window
                    snapshot['delivered_while_stopped'] = True
                else:
                    assert not window('Luma Chromium | ' + text), 'the suspended source has not provided pasted bytes'
                    snapshot['delivered_while_stopped'] = False
                assert any(w['id'] == chrome_window and w['active'] for w in windows())
                assert control.request('metrics')['clipboard_generation'] == generation
                if exit_source:
                    snapshot['before_exit_chromium_offset'] = (run/'chromium.log').stat().st_size
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            return snapshot

        def click_widget(kind, title, name):
            w = window(title)
            geometry = json.loads((run / f'{kind}-geometry.json').read_text())[name]
            offset = w['geometry_offset']
            scale = output()['scale'] if args.gtk_paste_output_cycle else 1
            ev('mousemove', round((w['x'] - offset['x'] + geometry[0] + geometry[2] / 2) * scale),
               round((w['y'] - offset['y'] + geometry[1] + geometry[3] / 2) * scale), 'click', 1)

        qt = wait(lambda: window('Luma Notes'), 'Qt application')
        gtk = wait(lambda: window('Luma GTK Probe'), 'GTK application')
        chrome = wait(lambda: window('Luma Chromium Probe'), 'Chromium application')
        result['client_backends'] = {label: client['backend'] for label, client in
                                     (('qt', qt), ('gtk', gtk), ('chromium', chrome))}
        assert set(result['client_backends'].values()) == {'wayland'}, result['client_backends']
        # Equal sizes alone can describe the previous set of Dock buttons.
        # Wait for all of this session's original clients before sampling
        # the center of one button. Do not click again if activation fails.
        probes = [qt, gtk, chrome]
        if not args.native_only:
            probes.append(wait(lambda: window('Luma X11 Probe'), 'initial X11 application'))

        def initial_dock():
            path = run / 'shell-state.json'
            if not path.is_file():
                return None
            shell = json.loads(path.read_text())
            rows = {row['application'] for row in shell.get('switcher_ui', {}).get('dock_buttons', [])}
            published = {w['id']: w['application'] for w in shell.get('state', {}).get('windows', [])}
            current = {w['id']: w['application'] for w in windows() if w['mapped'] and w['buffer']}
            if all(p['id'] in current and current[p['id']] in rows and published.get(p['id']) == current[p['id']]
                   for p in probes):
                return [current[p['id']] for p in probes]

        result['initial_dock_applications'] = wait(initial_dock, 'the Dock lists the original client windows')
        if not remote:
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
        chromium_identity = (chrome['id'], chrome['pid'], chrome['window_generation'])
        source_id = gtk['id']
        if args.gtk_paste_output_cycle:
            initial_output = output()
            scales = (1.25, 1.5, 2, initial_output['scale'])
        for index in range(args.gtk_paste_rounds):
            result['gtk_paste_iteration'] = index + 1
            text = f'GTK-to-Chromium-{index+1}' if args.gtk_paste_rounds > 1 else 'GTK-to-Chromium'
            paste_progress = dict(round=index+1, step='type in GTK')
            if args.gtk_paste_trace:
                paste_progress['offsets'] = {client: (run/f'{client}.log').stat().st_size
                                             for client in ('gtk','chromium')}
            # New application rows can still recenter the Dock at startup.
            activate(gtk, settle=index == 0)
            click_widget('gtk', 'Luma GTK Probe', 'entry')
            if args.gtk_paste_trace and args.with_ime and index+1 == args.gtk_paste_rounds:
                ev('key', 'ctrl+a', 'BackSpace', 'ctrl+space')
                type_text('nihao', paced=True)
                wait(lambda: client_state('gtk').get('preedit','').replace(' ', '') == 'nihao',
                     'the GTK editor shows the actual Fcitx preedit')
                ev('key', 'space')
                text = '你好'
                wait(lambda: (state := client_state('gtk')).get('text') == text and not state.get('preedit'),
                     'Fcitx commits the Chinese clipboard text in GTK')
                ev('key', 'ctrl+space')
            else:
                if index:
                    ev('key', 'ctrl+a')
                type_text(text, paced=True)
            wait(lambda: client_state('gtk').get('text') == text, 'GTK real input')
            if not index:
                capture(session['display'], session['xauthority'], run / 'gtk.png')
            paste_progress['step'] = 'publish GTK clipboard'
            paste_details = {}
            if args.gtk_copy_on_switch:
                shortcut = 'ctrl+x' if index % 2 else 'ctrl+c'
                prior, serial, offset, _ = copy_after_switch(gtk, chrome, shortcut)
                paste_details['copy_after_switch'] = dict(shortcut=shortcut, request_serial=serial)
                wait(lambda: any(match[1] != 'nil' for line in trace_lines('chromium', offset)
                                 if (match := CHROME_SELECTION.search(line))),
                     'Chromium receives the delayed GTK offer')
                generation = wait(lambda: current if (current := control.request('metrics')['clipboard_generation'])
                                  > prior else None, 'the delayed copy publishes after switching')
                limit = 2 if index else 1  # GTK may retire its old source before publishing the new one.
                assert generation <= prior + limit, 'GTK duplicate requests publish at most one selection'
                if shortcut == 'ctrl+x':
                    wait(lambda: not client_state('gtk').get('text'), 'the GTK source completes the cut')
            else:
                generation = copy_selection()
            if args.gtk_paste_output_cycle:
                paste_progress['step'] = 'apply output scale with GTK owning the clipboard'
                before = output()
                current = configure_scale(initial_output, scales[index % len(scales)])
                paste_details.update(copy_scale=before['scale'], paste_scale=current['scale'],
                                     output_configuration=current['configuration_id'], gtk_window=source_id)
                paste_progress['output'] = paste_details
                active_id = chromium_identity[0] if args.gtk_copy_on_switch else source_id
                assert any(w['id'] == active_id and w['active'] for w in windows())
                assert control.request('metrics')['clipboard_generation'] == generation
            paste_progress['step'] = 'activate Chromium'
            if not args.gtk_copy_on_switch:
                activate(chrome)
            if args.gtk_paste_reconnect:
                paste_progress['step'] = 'retire the RFB lease with Control held in Chromium'
                remote.input('keydown', 'Control_L')
                held = wait(lambda: m if (m := control.request('metrics'))['keyboard_pressed_count'] == 1
                            and m['keyboard_modifiers']['ctrl'] else None,
                            'the old lease holds Control')
                assert held['clipboard_generation'] == generation
                previous = remote
                retired = previous.close(control)
                fenced = control.request('metrics')
                assert fenced['clipboard_generation'] == generation
                assert fenced['keyboard_pressed_count'] == fenced['keyboard_forwarded_pressed_count'] == 0
                assert not fenced['keyboard_modifiers']['ctrl']
                paste_progress['step'] = 'restore the original Chromium focus on the new RFB lease'
                remote = RemoteInput(session, run, control, cookie=previous.cookie)
                assert remote.lease != previous.lease
                assert remote.active['lease_generation'] > previous.active['lease_generation']
                assert remote.active['terminal_count'] == retired['terminal_count']
                wait(lambda: any(w['id'] == chromium_identity[0] and w['active'] for w in windows()),
                     'the new lease restores focus to the original Chromium window')
                attached = control.request('metrics')
                assert attached['clipboard_generation'] == generation
                assert attached['keyboard_pressed_count'] == attached['keyboard_forwarded_pressed_count'] == 0
                assert not attached['keyboard_modifiers']['ctrl']
                paste_details['reconnect'] = dict(previous_lease=previous.active['lease_generation'],
                                                  new_lease=remote.active['lease_generation'],
                                                  terminal_count=retired['terminal_count'])
            replace_text = ['ctrl+a'] if index else []
            paste_progress['step'] = 'paste in Chromium'
            current_window = next(w for w in windows() if w['id'] == chromium_identity[0])
            scale = paste_details.get('paste_scale', 1)
            entry = (round((current_window['x'] + 120) * scale), round((current_window['y'] + 150) * scale))
            expected = text
            during_preedit = args.gtk_paste_during_preedit and index+1 == args.gtk_paste_rounds

            if during_preedit:
                paste_progress['step'] = 'compose Pinyin in the original Chromium editor'
                ev('mousemove', *entry, 'click', 1, 'key', 'ctrl+a', 'BackSpace', 'ctrl+space')
                type_text('nihao', paced=True)
                prefix = 'Luma Chromium composing | '

                def composing():
                    w = next(w for w in windows() if w['id'] == chromium_identity[0])
                    title = w['title']
                    if w['active'] and title.startswith(prefix):
                        preedit = title.removeprefix(prefix)
                        if preedit.replace(' ', '') == 'nihao':
                            return preedit

                preedit = wait(composing, 'Chromium displays live Fcitx Pinyin before paste')
                paste_progress['target_preedit'] = paste_details['target_preedit'] = preedit
                expected = preedit + text
                paste_progress['step'] = 'paste in Chromium with live Pinyin'

            def paste():
                if during_preedit:
                    ev('key', 'ctrl+v')
                else:
                    ev('mousemove', *entry, 'click', 1, 'key', *replace_text, 'ctrl+v')

            if args.gtk_paste_source_delay_ms:
                paste_details['delayed_source'] = paste_with_stopped_source(chromium_identity[0], gtk, generation,
                                                                         paste, expected)
            else:
                paste()
            chrome = wait(lambda: window('Luma Chromium | ' + expected), 'GTK to Chromium clipboard')
            assert (chrome['id'], chrome['pid'], chrome['window_generation']) == chromium_identity
            if args.gtk_paste_trace:
                paste_progress['step'] = 'correlate clipboard messages and DOM input'
                trace = wait(lambda: paste_trace(paste_progress['offsets'], expected),
                             'GTK sends the requested MIME and Chromium records the pasted text', 4)
                if args.gtk_paste_source_delay_ms:
                    assert (trace['offer'], trace['mime']) in paste_details['delayed_source']['requests']
                    assert control.request('metrics')['clipboard_generation'] == generation
                result.setdefault('gtk_paste_trace', []).append(
                    dict(round=index+1, clipboard_generation=generation, chromium_window=chrome['id'],
                         **paste_details, **trace))
            if args.gtk_paste_output_cycle or args.gtk_paste_reconnect:
                assert control.request('metrics')['clipboard_generation'] == generation
            if during_preedit:
                ev('key', 'ctrl+space')
                record('GTK paste in Chromium commits the live Pinyin before inserting the selection',
                       preedit=preedit, pasted=text, text=expected)
            result.setdefault('gtk_paste_values', []).append(text)
            paste_progress = None
        if args.gtk_paste_output_cycle and output()['scale'] != initial_output['scale']:
            configure_scale(initial_output, initial_output['scale'])
        if args.gtk_paste_output_cycle:
            chrome = next(w for w in windows() if w['id'] == chromium_identity[0])
        capture(session['display'], session['xauthority'], run / 'chromium.png')
        record('GTK input and GTK -> Chromium clipboard' if remote else 'native GTK input and GTK -> Chromium clipboard',
               text=text, browser_sandbox_disabled=False)

        text = 'Chromium-to-Qt'

        def copy_from_chromium():
            ev('key', 'ctrl+a')
            type_text(text, paced=True)
            wait(lambda: window('Luma Chromium | ' + text), 'Chromium real input')
            return copy_selection()

        if args.gtk_copy_on_switch:
            paste_progress = dict(step='a newer foreground copy supersedes the delayed GTK copy',
                                  offsets={name: (run/f'{name}.log').stat().st_size for name in ('gtk', 'chromium')})
            activate(gtk)
            click_widget('gtk', 'Luma GTK Probe', 'entry')
            ev('key', 'ctrl+a')
            type_text('Superseded-GTK-copy', paced=True)
            wait(lambda: client_state('gtk').get('text') == 'Superseded-GTK-copy', 'the GTK editor holds the old text')
            before, serial, _, latest = copy_after_switch(gtk, chrome, 'ctrl+c', while_suspended=copy_from_chromium)
            assert latest > before
        else:
            copy_from_chromium()
        activate(qt)
        ev('mousemove', qt['x'] + 100, qt['y'] + 180, 'click', 1, 'key', 'ctrl+a', 'ctrl+v')
        wait(lambda: (run / 'input.txt').exists() and (run / 'input.txt').read_text() == text, 'Chromium to Qt clipboard')
        record('Chromium input and Chromium -> Qt clipboard', text=text)
        if args.gtk_copy_on_switch:
            assert control.request('metrics')['clipboard_generation'] == latest
            record('the delayed GTK request cannot replace a newer foreground copy',
                   rejected_request_serial=serial, before=before, latest=latest, pasted=text)
            paste_progress = None

        activate(gtk)
        click_widget('gtk', 'Luma GTK Probe', 'dialog_button')
        dialog = wait(lambda: window('Luma GTK Probe Dialog'), 'GTK transient')
        assert dialog['parent'] == gtk['id'] and dialog['active']
        ev('type', '--clearmodifiers', 'dialog-focus')
        wait(lambda: client_state('gtk').get('dialog_text') == 'dialog-focus', 'GTK transient input')
        capture(session['display'], session['xauthority'], run / 'dialog.png')
        ev('key', 'Escape')
        wait(lambda: not client_state('gtk').get('dialog_open', True) and window('Luma GTK Probe')['active'], 'restore parent focus')
        record('GTK transient focus, input and restoration', parent_id=gtk['id'], dialog_id=dialog['id'])

        click_widget('gtk', 'Luma GTK Probe', 'combo')
        wait(lambda: window('Luma GTK Probe')['popup_count'] > 0, 'native popup mapped')
        capture(session['display'], session['xauthority'], run / 'popup.png')
        ev('key', 'Down', 'Return')
        wait(lambda: client_state('gtk').get('selection') == 'Second' and window('Luma GTK Probe')['popup_count'] == 0, 'popup selection and destruction')
        # First pointer movement after destruction must use the NEW position.
        click_widget('gtk', 'Luma GTK Probe', 'entry')
        ev('key', 'ctrl+a')
        ev('type', '--clearmodifiers', 'after-popup')
        wait(lambda: client_state('gtk').get('text') == 'after-popup', 'first click after popup closes')
        # External activation must dismiss a current popup and change actual focus.
        click_widget('gtk', 'Luma GTK Probe', 'combo')
        wait(lambda: window('Luma GTK Probe')['popup_count'] > 0, 'second native popup')
        activate(qt)
        wait(lambda: window('Luma GTK Probe')['popup_count'] == 0, 'dismiss popup on app activation')
        record('GTK popup grabs, keyboard selection, first subsequent click and external activation')

        if not args.native_only:
            x11 = wait(lambda: window('Luma X11 Probe'), 'X11 surface association')
            assert x11['backend'] == 'x11' and x11['role'] == 'application'
            result['client_backends']['xwayland'] = x11['backend']
            activate(x11)
            click_widget('x11', 'Luma X11 Probe', 'entry')
            ev('type', '--clearmodifiers', 'X11-to-Wayland')
            wait(lambda: client_state('x11').get('text') == 'X11-to-Wayland', 'X11 keyboard focus and real input')
            capture(session['display'], session['xauthority'], run / 'x11.png')
            copy_selection()
            activate(gtk)
            click_widget('gtk', 'Luma GTK Probe', 'entry')
            ev('key', 'ctrl+a', 'ctrl+v')
            wait(lambda: client_state('gtk').get('text') == 'X11-to-Wayland', 'X11 to Wayland clipboard')
            ev('key', 'ctrl+a')
            ev('type', '--clearmodifiers', 'Wayland-to-X11')
            copy_selection()
            activate(x11)
            click_widget('x11', 'Luma X11 Probe', 'entry')
            ev('key', 'ctrl+a', 'ctrl+v')
            wait(lambda: client_state('x11').get('text') == 'Wayland-to-X11', 'Wayland to X11 clipboard')
            record('X11 surface, real input and bidirectional Wayland clipboard', buffer=x11['buffer'])
            start = window('Luma X11 Probe')
            sx, sy = start['x'] + 150, start['y'] + 24
            ev('mousemove', sx, sy, 'mousedown', 1, 'sleep', .15,
               'mousemove', sx + 10, sy + 10, 'sleep', .15,
               'mousemove', sx + 100, sy + 50, 'sleep', .2, 'mouseup', 1)
            moved = wait(lambda: (w if (w := window('Luma X11 Probe')) and
                         (w['x'], w['y']) == (start['x'] + 100, start['y'] + 50) else None), 'X11 interactive move')
            dx, dy = resize_drag_delta(moved, control.state()['state'])
            result['x11_resize_delta'] = [dx, dy]
            sx, sy = moved['x'] + moved['width'] - 2, moved['y'] + moved['height'] - 2
            ev('mousemove', sx, sy, 'mousedown', 1, 'sleep', .15,
               'mousemove', sx + dx, sy + dy, 'sleep', .2, 'mouseup', 1)
            resized = wait(lambda: (w if (w := window('Luma X11 Probe')) and
                           (w['id'], w['x'], w['y']) == (start['id'], moved['x'], moved['y']) and
                           (w['width'], w['height']) == (start['width'] + dx, start['height'] + dy) else None),
                           'X11 interactive resize')
            capture(session['display'], session['xauthority'], run / 'x11-resized.png')
            record('X11 interactive move and resize', before=[start[k] for k in ['x','y','width','height']],
                   after=[resized[k] for k in ['x','y','width','height']])
            click_widget('x11', 'Luma X11 Probe', 'dialog_button')
            # Mapping precedes asynchronous client-owner proof. Require the
            # actual trusted relationship and focus, rather than assuming the
            # first buffered snapshot is already the completed transaction.
            dialog = wait(lambda: (w if (w := window('Luma X11 Probe Dialog'))
                          and w['parent'] == x11['id'] and w['active'] else None),
                          'X11 transient ownership and actual focus')
            assert dialog['parent'] == x11['id'] and dialog['active']
            ev('type', '--clearmodifiers', 'x11-dialog')
            wait(lambda: client_state('x11').get('dialog_text') == 'x11-dialog', 'X11 transient input')
            ev('key', 'Escape')
            wait(lambda: not client_state('x11').get('dialog_open', True) and window('Luma X11 Probe')['active'], 'X11 parent focus restoration')
            record('X11 transient focus, input and restoration')
            bad_env = dict(env, DISPLAY=session['xwayland_display'], XAUTHORITY='/dev/null')
            denied = subprocess.run(['xdpyinfo'], env=bad_env, capture_output=True, timeout=5)
            assert denied.returncode != 0, 'X11 accepted a connection without the private cookie'
            record('X11 rejects connections without the session cookie')
        if args.clipboard_retire_before_eof:
            from selection_fixture import SelectionFixture, build_client

            build = run / 'selection-build'
            binary = build_client(build)
            result['clipboard_fixture'] = json.loads((build / 'selection-build.json').read_text())
            prefix = 'Luma Chromium | '
            mime = 'text/plain;charset=utf-8'
            payload = run / 'pending-clipboard.txt'
            payload.write_text('Clipboard from the controlled source')

            def publish_held_offer(source, probe, path, shortcut='Tab', markers=()):
                activate(probe)
                focused = source.wait(lambda value: value if value['keyboard_focus'] else None,
                                      'the selection fixture receives keyboard focus')
                ev('key', shortcut)
                source.wait(lambda value: value['input_serial'] != focused['input_serial'],
                            'the selection fixture receives a new input serial')
                previous = control.request('metrics')['clipboard_generation']
                source.command('hold-send', mime)
                source.command('offer', mime, path, *markers)
                wait(lambda: control.request('metrics')['clipboard_generation'] > previous, 'the clipboard changes')

            def blocked_pastes():
                return control.request('metrics')['ime_gate']['counters'].get('chromium_paste_blocked', 0)

            def active_send_ids(state):
                return {job['id'] for job in state['send']['transfers'] if job['active']}

            def begin_held_paste(source, probe, text):
                markers = ('application/x-luma-sensitive',) if args.uncached_source_marker else ()
                publish_held_offer(source, probe, payload, markers=markers)
                if markers:
                    source.command('sync')
                    assert not source.state()['send']['active'], 'sensitive content must not be prefetched'
                activate(window(prefix + text))
                offset = (run/'chromium.log').stat().st_size
                ev('key', 'ctrl+a', 'ctrl+v')
                pending = source.wait(active_send_ids, 'Chromium requests the held MIME')
                assert all(job['bytes'] == 0 for job in source.state()['send']['transfers'] if job['active'])
                assert window(prefix + text)['active']
                return offset, pending

            original = payload.read_text()
            with SelectionFixture(binary, session, run, name='clipboard-retirement', debug=True) as source:
                probe = wait(lambda: window('Luma Selection Probe'), 'the selection fixture maps')
                paste_progress = dict(step='complete-send', offsets={'chromium': (run/'chromium.log').stat().st_size})
                begin_held_paste(source, probe, 'Chromium-to-Qt')
                source.command('resume-send')
                wait(lambda: window(prefix + original), 'Chromium inserts the completed transfer')
                record('Chromium pastes the matching text once the held pipe delivers it')

                if args.require_clipboard_paste_guard:
                    path = run / 'clipboard-guarded-paste.txt'
                    replacement = 'Clipboard captured after the first shortcut'
                    path.write_text(replacement)
                    paste_progress = dict(step='acquire-before-paste',
                                          offsets={'chromium': (run/'chromium.log').stat().st_size})
                    publish_held_offer(source, probe, path, 'ctrl+c')
                    active_captures = source.wait(lambda state: state['send']['active'],
                                                  'the compositor asks the active source for copied text')
                    target = window(prefix + original)
                    activate(target)
                    offset = (run/'chromium.log').stat().st_size
                    blocked = blocked_pastes()
                    ev('key', 'ctrl+a', 'ctrl+v')
                    wait(lambda: blocked_pastes() == blocked + 1, 'the incomplete copy blocks one paste shortcut')
                    assert source.state()['send']['active'] == active_captures
                    assert not any(RECEIVE_SELECTION.search(line) for line in trace_lines('chromium', offset))
                    assert window(prefix + original)['active']
                    source.command('resume-send')
                    wait(lambda: control.request('metrics').get('clipboard_snapshot_formats', 0),
                         'the original copy becomes available')
                    ev('key', 'ctrl+v')
                    received = wait(lambda: window(prefix + replacement), 'a fresh paste inserts the complete copy')
                    assert received['id'] == target['id']
                    assert blocked_pastes() == blocked + 1
                    original = replacement
                    record('Chromium blocks a paste during clipboard acquisition and accepts a fresh paste afterwards')

                    paste_progress = dict(step='retire-an-incomplete-copy',
                                          offsets={'chromium': (run/'chromium.log').stat().st_size})
                    publish_held_offer(source, probe, path, 'ctrl+c')
                    source.wait(lambda state: state['send']['active'], 'the new copy has an open capture pipe')
                    activate(received)
                    blocked = blocked_pastes()
                    offset = (run/'chromium.log').stat().st_size
                    ev('key', 'ctrl+a', 'ctrl+v')
                    wait(lambda: blocked_pastes() == blocked + 1, 'an incomplete replacement prevents a paste')
                    previous = control.request('metrics')['clipboard_generation']
                    source.command('retire-source')
                    source.command('sync')
                    source.command('abort-send')
                    assert control.request('metrics')['clipboard_generation'] > previous
                    wait(lambda: any(match.group(1) == 'nil' for line in trace_lines('chromium', offset)
                                     if (match := CHROME_SELECTION.search(line))),
                         'Chromium receives the incomplete copy withdrawal')
                    ev('key', 'ctrl+v')
                    wait(lambda: blocked_pastes() == blocked + 2, 'a paste after withdrawal is blocked')
                    assert window(prefix + original)['active']
                    assert not any(RECEIVE_SELECTION.search(line) for line in trace_lines('chromium', offset))
                    record('Chromium preserves selected text when a copy is withdrawn before providing bytes')

                paste_progress = dict(step='retire-before-eof', offsets={'chromium': (run/'chromium.log').stat().st_size})
                offset, pending = begin_held_paste(source, probe, original)
                published = control.request('metrics')['clipboard_generation']
                offer = wait(lambda: next((match[1] for line in trace_lines('chromium', offset)
                                           if (match := RECEIVE_SELECTION.search(line)) and match[2] == mime),
                                          None), 'the held transfer identifies its Chromium offer')
                source.command('retire-source')
                source.command('sync')
                assert control.request('metrics')['clipboard_generation'] > published
                retired = time.monotonic()

                def selection_removed():
                    return any(match.group(1) == 'nil' for line in trace_lines('chromium', offset)
                               if (match := CHROME_SELECTION.search(line)))

                try:
                    wait(selection_removed, 'Chromium receives selection(nil) with the pipe open', 1)
                except AssertionError:
                    pass
                nil_before_eof = selection_removed()
                if nil_before_eof:
                    time.sleep(.3)
                destroyed_before_eof = any(f'wl_data_offer{offer}.destroy()' in line
                                            for line in trace_lines('chromium', offset))
                state = source.state()
                open_sends = active_send_ids(state)
                assert pending <= open_sends, (pending, open_sends)
                send = state['send']
                assert all(job['bytes'] == 0 for job in send['transfers'] if job['active'])
                assert window(prefix + original)['active']
                held_after_retire_ms = round((time.monotonic() - retired) * 1000)

            wait(selection_removed, 'Chromium receives the revoked offer by the end of the transfer')
            wait(lambda: any(event['type'] == 'keyup' and event.get('code') == 'KeyV'
                             for line in trace_lines('chromium', offset) if (event := dom_event(line))),
                 'Chromium drains the clipboard shortcut')
            ev('key', 'End')
            marker = 'Echo'
            type_text(marker, paced=True)
            recovered = wait(lambda: window(prefix + original + marker) or window(prefix + marker),
                             'the same Chromium editor receives typing after EOF')
            assert (recovered['id'], recovered['pid'], recovered['window_generation']) == chromium_identity
            preserved = recovered['title'] == prefix + original + marker
            if not preserved:
                assert any(event['type'] == 'input' and event['target'] == 'entry' and event.get('value') == ''
                           for line in trace_lines('chromium', offset) if (event := dom_event(line)))
            record('Chromium finishes a paste whose selection was retired with an open pipe',
                   selection_nil_before_eof=nil_before_eof, held_after_retire_ms=held_after_retire_ms,
                   chromium_offer_destroyed_before_eof=destroyed_before_eof,
                   initial_pending_requests=len(pending), open_requests_before_eof=len(open_sends),
                   bytes_before_eof=sum(job['bytes'] for job in send['transfers'] if job['active']),
                   selected_text_preserved=preserved, sensitive_source=args.uncached_source_marker)
            existing = recovered['title'].removeprefix(prefix)
            offset = (run/'chromium.log').stat().st_size
            blocked = blocked_pastes()
            ev('key', 'ctrl+a', 'ctrl+v')

            def paste_finished():
                if blocked_pastes() == blocked + 1:
                    return 'blocked'
                if any(event['type'] == 'keyup' and event.get('code') == 'KeyV'
                       for line in trace_lines('chromium', offset) if (event := dom_event(line))):
                    return 'forwarded'

            outcome = wait(paste_finished, 'the repeat paste is blocked or delivered after selection loss')
            assert not any(RECEIVE_SELECTION.search(line) for line in trace_lines('chromium', offset))
            typed = [event['value'] for line in trace_lines('chromium', offset) if
                     (event := dom_event(line)) and event['type'] == 'input' and event['target'] == 'entry']
            assert not typed or typed == ['']
            if args.require_clipboard_paste_guard:
                assert outcome == 'blocked' and not typed and window(prefix + existing)['active']
                ev('key', 'ctrl+shift+v')
                wait(lambda: blocked_pastes() == blocked + 2, 'paste without formatting also waits for data')
                wait(lambda: not control.request('metrics')['keyboard_pressed_count'],
                     'the intercepted paste releases all physical keys')
                ev('key', 'End', 'v')
                wait(lambda: window(prefix + existing + 'v'), 'ordinary V still types after both blocked shortcuts')
            record('Chromium handles a paste begun without an advertised clipboard offer',
                   shortcut=outcome, selected_text_preserved=not typed)
            if args.require_uncached_paste_preservation:
                assert preserved, 'a zero-byte uncached paste erased the original selection'
            paste_progress = None
        if args.gtk_paste_source_exit:
            paste_progress = dict(step='copy selection from the GTK source before it exits',
                                  offsets={name: (run/f'{name}.log').stat().st_size for name in ('gtk', 'chromium')})
            activate(gtk)
            click_widget('gtk', 'Luma GTK Probe', 'entry')
            ev('key', 'ctrl+a')
            lost_text = 'GTK-source-exit'
            type_text(lost_text, paced=True)
            wait(lambda: client_state('gtk').get('text') == lost_text, 'the exiting source has the exact text')
            if args.gtk_copy_by_menu:
                previous = control.request('metrics')['clipboard_generation']
                offset = (run/'gtk.log').stat().st_size
                ev('key', 'ctrl+a', 'shift+F10')
                wait(lambda: any(re.search(r'xdg_popup[@#]\d+\.configure\(', line)
                                 for line in trace_lines('gtk', offset)), 'GTK entry context menu is open')
                capture(session['display'], session['xauthority'], run/'gtk-copy-menu.png')
                # GTK's entry menu starts with Cut and Copy. Select Copy using the menu itself.
                ev('key', 'Home', 'Down', 'Return')
                wait(lambda: any(SET_SELECTION.search(line) for line in trace_lines('gtk', offset)),
                     'the GTK menu item publishes the clipboard')
                assert client_state('gtk')['text'] == lost_text, 'Copy leaves the entry unchanged'
                generation = control.request('metrics')['clipboard_generation']
                assert generation > previous
            else:
                generation = copy_selection()
            snapshot_formats = control.request('metrics').get('clipboard_snapshot_formats', 0)
            if args.require_gtk_paste_snapshot:
                snapshot_formats = wait(
                    lambda: (metrics := control.request('metrics'))['clipboard_generation'] == generation
                    and metrics.get('clipboard_snapshot_formats'),
                    'the copied UTF-8 text is available before the source is stopped', 3)
            activate(chrome)
            original_text = 'Chromium-to-Qt'
            title_prefix = 'Luma Chromium | '
            target_title = title_prefix + original_text
            wait(lambda: window(target_title), 'the original Chromium editor keeps its previous text')
            paste_progress['step'] = 'retire GTK after Chromium has requested its data'
            delayed = paste_with_stopped_source(chromium_identity[0], gtk, generation,
                                                lambda: ev('key', 'ctrl+a', 'ctrl+v'), lost_text,
                                                exit_source=True)
            wait(lambda: all(w['id'] != source_id for w in windows()), 'the original GTK window is retired')
            retired = wait(lambda: metrics if (metrics := control.request('metrics'))['clipboard_generation'] > generation
                           else None, 'the dead GTK selection changes ownership')
            retained = bool(retired.get('clipboard_snapshot_formats'))
            assert retained or not args.require_retained_gtk_copy
            selections = wait(lambda: CHROME_SELECTION.findall('\n'.join(
                trace_lines('chromium', delayed['before_exit_chromium_offset']))),
                'the original Chromium client receives the new selection state')
            assert ('nil' not in selections) if retained else selections[-1] == 'nil'
            from_snapshot = delayed['delivered_while_stopped']
            assert not args.require_gtk_paste_snapshot or from_snapshot
            ev('key', 'End')
            marker = 'Echo'
            type_text(marker, paced=True)
            if from_snapshot:
                recovered = wait(lambda: window(title_prefix + lost_text + marker),
                                 'the pasted text survives the source exit')
            else:
                recovered = wait(lambda: window(title_prefix + marker) or window(target_title + marker),
                                 'the pending paste does not block later input or insert stale data')
            assert (recovered['id'], recovered['pid'], recovered['window_generation']) == chromium_identity
            preserved = None if from_snapshot else recovered['title'] == target_title + marker
            if preserved is False:
                assert any(event['type'] == 'input' and event['target'] == 'entry' and event.get('value') == ''
                           for line in trace_lines('chromium', delayed['before_exit_chromium_offset'])
                           if (event := dom_event(line))), 'verify Chromium cleared the selected text on empty paste'

            if retained:
                ev('key', 'ctrl+a', 'ctrl+v')
                pasted = wait(lambda: window(title_prefix + lost_text), 'the original editor pastes again after GTK exits')
                assert pasted['title'] == title_prefix + lost_text and pasted['id'] == chromium_identity[0]

            paste_progress['step'] = 'paste a new native selection into the original Chromium window'
            activate(qt)
            current_qt = next(w for w in windows() if w['id'] == qt['id'])
            ev('mousemove', current_qt['x'] + 100, current_qt['y'] + 180, 'click', 1, 'key', 'ctrl+a')
            replacement = 'Qt-after-source-exit'
            type_text(replacement, paced=True)
            wait(lambda: (run/'input.txt').read_text() == replacement, 'Notes holds the exact replacement text')
            published = copy_selection()
            activate(recovered)
            ev('key', 'ctrl+a', 'ctrl+v')
            actual = wait(lambda: window('Luma Chromium | ' + replacement), 'the original editor pastes a fresh offer')
            assert (actual['id'], actual['pid'], actual['window_generation']) == chromium_identity
            check = ('Chromium pastes captured GTK text while the origin is stopped and keeps it on exit'
                     if from_snapshot else
                     'GTK exits during an actual pending Chromium paste and a fresh selection succeeds')
            record(check,
                   requested_formats=delayed['requests'],
                   selection_generations=[generation, retired['clipboard_generation'], published],
                   chromium_window=actual['id'], selected_text_preserved=preserved,
                   delivered_while_stopped=from_snapshot, snapshot_formats_before_stop=snapshot_formats,
                   retained_after_exit=retained, copy_method='menu' if args.gtk_copy_by_menu else 'shortcut',
                   replacement=replacement)
            paste_progress = None
        result['windows'] = windows()
        result['versions'] = {'gtk': '3.24.38', 'qt': '6.11.3',
                              'chromium': subprocess.check_output(['chromium', '--version'], text=True).strip(),
                              'xwayland': '24.1.14 (software build)' if not args.native_only else None}
        result['passed'] = True
except Exception as error:
    result.update(passed=False, error=str(error))
    if session:
        try:
            with ControlClient(session['runtime']) as control:
                result['failure_state'] = control.state()['state']
            result['failure_clients'] = {kind: client_state(kind) for kind in ('gtk', 'x11')}
        except Exception as snapshot_error:
            result['failure_snapshot_error'] = str(snapshot_error)
        capture(session['display'], session['xauthority'], run / 'failure.png')
    raise
finally:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        stdout, stderr = process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    print(run)
    try:
        if run.exists():
            (run/'launcher.log').write_bytes(stdout+stderr)
        if session:
            result['launcher_exit'] = process.returncode
            assert process.returncode == 0, 'private session launcher did not exit cleanly'
            assert not Path(session['runtime']).exists(), 'private runtime was not cleaned'
            assert displays and all(path_identity(path) != identity for path, identity in displays.items()), (
                'an original private display path was not cleaned')
            if bundle:
                assert releases.validate(name)[1] == bundle, 'the installed bundle changed during validation'
            record('session runtime and display cleanup')
    except Exception as error:
        result.update(passed=False, cleanup_error=str(error))
        raise
    finally:
        display_pins.close()
        if run.exists():
            (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
