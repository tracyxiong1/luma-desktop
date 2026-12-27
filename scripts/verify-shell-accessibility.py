#!/usr/bin/env python3
"""Real Launcher keyboard/AT-SPI actions on a private display and D-Bus session.

The full suite opens the Launcher with its mouse button. The entry suite uses
AT-SPI Press from application focus, without a physical popup gesture. It can
also verify speech with an isolated Orca runtime.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import time
import traceback

from application_model import install_fixture_entry, process_start
from capture import capture
from control_client import ControlClient
from validation import (record_bundle_seal, shell_receipts_source, source_digests, supervised_shell_entry,
                        verification_root, verifier_session_env, wait)
from validation_dock import activate_window
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def path_identity(path):
    try:
        value = path.stat()
        return value.st_dev, value.st_ino, value.st_uid
    except FileNotFoundError:
        return None


def live_process(pid, start):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        return fields[19] == start and fields[0] != 'Z'
    except FileNotFoundError:
        return False


def popup_subtree(nodes, name='Applications'):
    """Follow real GetChildren edges, not every historical event's object path."""
    by_path = {node['path']: node for node in nodes if not node.get('error')}
    queue = [node['path'] for node in nodes if node.get('role') == 'dialog'
             and node.get('name') == name and 'showing' in node.get('states', [])]
    seen, result = set(), []
    while queue:
        path = queue.pop(0)
        if path in seen or path not in by_path:
            continue
        seen.add(path)
        node = by_path[path]
        result.append(node)
        queue.extend(child for service, child in node.get('children', []) if service == node['service'])
    return result


def source_hashes(with_orca=False, product=ROOT):
    drivers = ['scripts/control_client.py', 'scripts/control_frames.py', 'scripts/validation.py',
               'scripts/validation_dock.py', 'scripts/validation_remote.py', 'scripts/validation_accessible_entry.py',
               'scripts/verify-remote-input-integration.py', 'scripts/verify-shell-accessibility.py',
               'scripts/capture.py', 'tests/clients/atspi_probe.py']
    if with_orca:
        drivers.append('scripts/validation_orca.py')
    if product != ROOT:
        drivers.append('scripts/releasectl.py')
    paths = ['shell/main.py', 'shell/catalog_search.py', shell_receipts_source(product), 'shell/Shell.qml', 'shell/Probe.qml',
             supervised_shell_entry(product), 'shell/popup_authority.py',
             'scripts/run-session.sh', 'scripts/run-session.py', 'scripts/env.sh',
             'scripts/qt_runtime.py', 'scripts/display_lease.py', 'scripts/application_model.py',
             'scripts/application_service.py', 'scripts/application_process.py',
             'scripts/desktop_catalog.py', 'tests/clients/launcher_probe.py', 'tests/clients/qt_bootstrap.py',
             'scripts/launch-ime.py', 'dependencies/ime-host-packages.tsv',
             'scripts/bootstrap-qt-wayland.sh', 'dependencies/qt-wayland-sources.sha256',
             'protocols/luma-shell-input-v1.xml',
             'dependencies/qt-build-packages.txt', 'dependencies/qt-build-packages.sha256',
             'dependencies/build-tools.txt', 'shell/requirements.txt',
             'dependencies/smithay/source.json', 'Cargo.toml', 'Cargo.lock']
    if (product/'shell/AccessibleAnnouncement.qml').is_file():
        paths.append('shell/AccessibleAnnouncement.qml')
    paths += [str(p.relative_to(product)) for p in sorted((product/'crates/luma-compositor/src').rglob('*.rs'))]
    paths += [str(p.relative_to(product)) for p in sorted((product/'dependencies/smithay').glob('*.patch'))]
    paths += [str(p.relative_to(product)) for p in sorted((product/'dependencies/qt-wayland').iterdir()) if p.is_file()]
    hashes = source_digests(ROOT, product, drivers=drivers, runtime=paths)
    if product != ROOT:
        hashes['driver/scripts/application_model.py'] = digest(ROOT/'scripts/application_model.py')
    return hashes


def qt_mapping(pid, build, product=None):
    expected = {'/libQt6WaylandClient.so.': build['library_sha256'],
                '/libQt6Gui.so.': build['gui_library_sha256'],
                '/wayland-shell-integration/libxdg-shell.so': build['xdg_shell_plugin_sha256']}

    def mapped():
        lines = Path(f'/proc/{pid}/maps').read_text().splitlines()
        paths = {name: {line.split(maxsplit=5)[-1] for line in lines if name in line} for name in expected}
        return paths if all(paths.values()) else None

    values = {}
    if product:
        assert Path('/proc', str(pid), 'cwd').resolve(strict=True) == product
    for name, paths in wait(mapped, 'the session process has loaded Qt Wayland and its shell plugin').items():
        assert not any(path.endswith(' (deleted)') for path in paths), (name, paths)
        if product:
            assert all(Path(path).resolve(strict=True).is_relative_to(product/'.local/qt-wayland') for path in paths)
        hashes = {path: digest(Path(path)) for path in paths}
        assert all(value == expected[name] for value in hashes.values()), hashes
        values.update(hashes)
    return dict(pid=pid, library_sha256=values)


class Accessibility:
    def __init__(self, session, run, *, namespace=None):
        environment = dict(os.environ,
            PYTHONPATH=str(ROOT/'.local/compat/usr/lib/python3/dist-packages'),
            GI_TYPELIB_PATH=str(ROOT/'.local/compat/usr/lib/x86_64-linux-gnu/girepository-1.0'),
            LD_LIBRARY_PATH=str(ROOT/'.local/compat/usr/lib/x86_64-linux-gnu'))
        command = ['/usr/bin/python3', str(ROOT/'tests/clients/atspi_probe.py'),
                   '--session-bus', session['dbus_address'], '--shell-pid', str(session['shell_pid']),
                   '--event-log', str(run/'atspi-events.jsonl')]
        descriptors = ()
        if namespace is not None:
            command = namespace.in_session_namespace(command)
            descriptors = tuple(namespace.namespace_fds)
        with (run/'atspi.log').open('wb') as log:
            self.process = subprocess.Popen(command, env=environment, pass_fds=descriptors,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
        self.sequence, self.last = 0, []

    def request(self, command, **fields):
        self.sequence += 1
        self.process.stdin.write(json.dumps(dict(command=command, id=self.sequence, **fields))+'\n')
        self.process.stdin.flush()
        if not select.select([self.process.stdout], [], [], 10)[0]:
            raise TimeoutError('AT-SPI client did not reply')
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('AT-SPI client exited; see atspi.log')
        reply = json.loads(line)
        assert reply['id'] == self.sequence
        if 'error' in reply:
            raise RuntimeError(reply['error'])
        return reply['result']

    def snapshot(self):
        self.last = self.request('snapshot')
        return self.last

    def find(self, name, role=None, focused=False, selected=False):
        return next((node for node in self.snapshot() if not node.get('error')
                     and node.get('name') == name and (role is None or node.get('role') == role)
                     and 'showing' in node['states'] and 'visible' in node['states']
                     and (not focused or 'focused' in node['states'])
                     and (not selected or 'selected' in node['states'])), None)

    def node(self, name, role=None, **states):
        return wait(lambda: self.find(name, role, **states), f'AT-SPI {name} {states}')

    def focused_node(self, name, role):
        # A full tree walk can consume a significant part of a short test
        # window. Read the live node first and fall back for missing events.
        node = self.request('focus_candidate')
        if (node and not node.get('error') and node.get('name') == name and node.get('role') == role
                and {'showing', 'visible', 'focused'} <= set(node['states'])):
            return node
        return self.node(name, role, focused=True)

    def press(self, name, role=None):
        node = self.node(name, role)
        assert self.request('press', path=node['path']) is True
        return node

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--with-ime', action='store_true', help='also verify fresh Fcitx preedit/commit after popup close')
    parser.add_argument('--orca-runtime', type=Path, help='also verify speech in an entry suite')
    parser.add_argument('--orca-pointer-first', action='store_true',
                        help='open the Launcher with a pointer before the remote keyboard entry')
    parser.add_argument('--fresh-shell', action='store_true',
                        help='start a new Shell with the pointer on Notes before the first AT-SPI Press')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--rapid-reopen-only', type=int, metavar='COUNT',
                        help='only exercise 1–100 immediate Escape/reopen cycles and final editor input')
    modes.add_argument('--accessible-entry-only', action='store_true')
    modes.add_argument('--remote-entry-gate-only', action='store_true')
    args = parser.parse_args()
    if args.fresh_shell and not args.accessible_entry_only:
        parser.error('--fresh-shell requires --accessible-entry-only')
    if args.orca_runtime and not (args.accessible_entry_only or args.remote_entry_gate_only):
        parser.error('--orca-runtime requires --accessible-entry-only or --remote-entry-gate-only')
    if args.orca_pointer_first and not (args.orca_runtime and args.remote_entry_gate_only):
        parser.error('--orca-pointer-first requires the authenticated RFB entry suite with Orca')
    if args.rapid_reopen_only is not None and not 1 <= args.rapid_reopen_only <= 100:
        parser.error('--rapid-reopen-only must be between 1 and 100')
    product, bundle = ROOT, None
    command = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    if args.installed_bundle:
        from releasectl import Releases

        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(bundle_name)
        command = ['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                   'launch', '--bundle', bundle_name, '--']
    run = (args.output_dir or verification_root(ROOT)/
           f'shell-accessibility-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    session_dir = run/'session'
    result = dict(scope=__doc__, source_sha256=source_hashes(args.orca_runtime, product), checks=[], passed=False,
                  with_ime=args.with_ime, fresh_shell=args.fresh_shell, with_orca=bool(args.orca_runtime), orca_pointer_first=args.orca_pointer_first,
                  mode='remote-entry-gate-only' if args.remote_entry_gate_only else
                  'accessible-entry-only' if args.accessible_entry_only else
                  'rapid-reopen-only' if args.rapid_reopen_only else 'full',
                  gpu_validation=False, limitations=['Private software session; full I06 and hardware acceptance pending'])
    if bundle:
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
    references = {str(pid): process_start(pid) for pid in (4011, 4870)}
    reference_display = {str(p): (p.stat().st_dev, p.stat().st_ino) for p in
                         (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')) if p.exists()}
    supervisor = session = control = accessibility = remote = orca = None
    owned, display_paths = {}, {}
    stage, expected_text = 'private startup', 'accessibility-keeps-original'
    fixture_id = 'org.luma.LauncherProbe.desktop'

    def save():
        (run/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        save()
        print(name, flush=True)

    def own(pid):
        if pid not in owned and (start := process_start(pid)):
            owned[pid] = (start, os.pidfd_open(pid))

    def descendants(pid):
        try:
            children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
        except FileNotFoundError:
            return
        for child in map(int, children):
            own(child)
            descendants(child)

    def ev(*arguments):
        with (run/'input.jsonl').open('a') as output:
            output.write(json.dumps(dict(time_ns=time.monotonic_ns(), arguments=arguments))+'\n')
        if remote:
            remote.input(*arguments)
        else:
            subprocess.run(['xdotool', *map(str, arguments)], check=True, capture_output=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

    def diagnostic():
        return read(session_dir/'shell-state.json')

    def state():
        return control.state()['state']

    def note():
        return next((w for w in state()['windows'] if w['pid'] == session['demo_pid'] and w['mapped']), None)

    def note_text():
        return read(session_dir/'qt-ime.json').get('text')

    def launch():
        return next((row for row in reversed(read(session_dir/'application-service-state.json').get('launches', []))
                     if row['desktop_id'] == fixture_id), None)

    def launcher_result():
        return next((row for row in diagnostic().get('filtered_catalog', []) if row['desktop_id'] == fixture_id), None)

    def catalog_event_mark():
        events = accessibility.request('events')
        return events[-1]['sequence'] if events else 0

    def registered_event_types():
        return {value.casefold().replace('-', '').rstrip(':')
                for value in accessibility.request('registered_event_types')}

    def replace_shell(*, crash):
        nonlocal session
        old_shell = session['shell_pid']
        descendants(supervisor.pid)
        old_shell_ids = [w['id'] for w in state()['windows'] if w['pid'] == old_shell]
        old_epoch = control.epoch
        # Only signal descendants of this verifier's isolated session.
        target = old_shell if crash else session['session_pid']
        assert target in owned and process_start(target) == owned[target][0]
        signal.pidfd_send_signal(owned[target][1], signal.SIGKILL if crash else signal.SIGUSR1)

        def recovered_shell():
            manifest = read(session_dir/'session.json')
            if not manifest or manifest['shell_pid'] == old_shell:
                return None
            own(manifest['shell_pid'])
            value = state()
            shell = next((w for w in value['windows'] if w['pid'] == manifest['shell_pid']
                          and w['role'] == 'shell' and w['mapped'] and w['buffer'] and w['visible']), None)
            diagnostic_value = diagnostic()
            if (not shell or shell['id'] not in control.request('metrics')['presented_windows']
                    or not any(w['pid'] == manifest['shell_pid'] and w['mapped']
                               for w in diagnostic_value.get('state', {}).get('windows', []))
                    or diagnostic_value.get('catalog_popup_visible') is not False
                    or not diagnostic_value.get('application_service_ready')):
                return None
            return dict(manifest=manifest, state=value, shell=shell)

        replacement = wait(recovered_shell, 'replacement Shell mapped, presented and synchronized', 20)
        new_session = replacement['manifest']
        assert new_session['shell_restarts'] == session['shell_restarts'] + 1
        for key in ('session_pid', 'compositor_pid', 'demo_pid'):
            assert new_session[key] == session[key] and process_start(session[key]) == owned[session[key]][0]
        session = new_session
        result['running_qt_mappings'].append(qt_mapping(session['shell_pid'], session['qt_build'],
                                                         product if bundle else None))
        descendants(supervisor.pid)
        assert control.epoch == old_epoch
        assert not any(w['id'] in old_shell_ids for w in replacement['state']['windows'])
        assert replacement['shell']['popup_count'] == 0
        registration = accessibility.request('retarget', pid=session['shell_pid'])
        registration = registration or wait(lambda: accessibility.request('locate'), 'replacement Shell AT-SPI registration')
        return dict(old_shell=old_shell, new_shell=session['shell_pid'], old_shell_ids=old_shell_ids,
                    new_registration=registration)

    def start_screen_reader():
        nonlocal orca
        focus_events = {'object:statechanged:focused', 'window:activate'}
        before = registered_event_types()
        assert not focus_events & before, before
        orca = OrcaSpeech(args.orca_runtime, session, run)
        speech = orca.start()
        spoken_ns = time.monotonic_ns()
        # Orca can finish synthesizing its startup message before subscribing
        # to focus events. Send the first input after the real subscriptions.
        listeners = wait(lambda: types if focus_events <= (types := registered_event_types()) else None,
                         'Orca registers for focus changes and window activation')
        record('Orca starts actual eSpeak NG speech and registers for focus events', speech=speech,
               focus_subscriptions=sorted(focus_events), after_startup_speech_ns=time.monotonic_ns()-spoken_ns)
        return listeners

    def focus_receipt(node, after):
        return wait(lambda: next((event for event in accessibility.request('events', after=after)
                                  if event['sender'] == node['service'] and event['path'] == node['path']
                                  and event['member'] == 'StateChanged' and event['args'][:2] == ['focused', 1]), None),
                    'the real focused control emits an AT-SPI focus event')

    def catalog_feedback(name, after):
        standard = 'object:announcement' in registered_event_types()
        if standard:
            announcements = [event for event in accessibility.request('events', after=after)
                             if event['member'] == 'Announcement' and event['args'][3] == name]
            assert len(announcements) == 1 and announcements[0]['args'][1:3] == [1, 0], announcements
            event = announcements[0]
            node = wait(lambda: next((item for item in accessibility.snapshot()
                                      if item.get('name') == name and item.get('role') == 'label'
                                      and item.get('service') == event['sender'] and item.get('path') == event['path']
                                      and 'showing' in item.get('states', [])), None),
                        'the visible label that sent the announcement')
            assert not accessibility.find(name, 'notification')
        else:
            node = accessibility.node(name, 'notification')
            events = [event for event in accessibility.request('events', after=after)
                      if event['sender'] == node['service'] and event['path'] == node['path']]
            announcements = [event for event in events if event['member'] == 'Announcement']
            assert not announcements and any(event['member'] == 'StateChanged'
                                             and event['args'][:2] == ['showing', 1] for event in events), events
        assert 'focused' not in node['states']
        return dict(role=node['role'], standard=standard, events=announcements)

    def probe():
        row = launch()
        return read(session_dir/'applications'/row['instance']/'probe.json') if row else {}

    def fixture_window():
        row = launch()
        return next((w for w in state()['windows'] if row and w['pid'] == row['pid'] and w['mapped']), None)

    def visible_point(rect, blocked):
        x, y, width, height = rect
        return next(((px, py) for py in range(y + 8, y + height - 8, 8)
                     for px in range(x + 8, x + width - 8, 8)
                     if not any(bx <= px < bx + bw and by <= py < by + bh for bx, by, bw, bh in blocked)), None)

    def covering_rects(windows, editor_id):
        return [[w['x'], w['y'], w['width'], w['height']] for w in windows
                if w['id'] != editor_id and w['visible'] and w['role'] != 'background']

    def click_note(suffix):
        editor = note()
        current = state()
        rect = [editor['x']+24, editor['y']+84, editor['width']-48, editor['height']-108]
        point = visible_point(rect, covering_rects(current['windows'], editor['id']))
        assert point, 'No exposed Notes editor after closing the popup'
        scale = current['outputs'][0]['scale']
        ev('mousemove', *(round(axis*scale) for axis in point), 'click', 1)
        returned(suffix)

    def open_directory():
        assert not diagnostic().get('catalog_popup_visible')
        shell = next(w for w in state()['windows'] if w['role'] == 'shell' and w['mapped'])
        scale = state()['outputs'][0]['scale']
        geometry = wait(lambda: diagnostic().get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                        'presented Launcher geometry')
        ev('mousemove', round((shell['x']+geometry['x']+geometry['width']/2)*scale),
           round((shell['y']+geometry['y']+geometry['height']/2)*scale), 'click', 1)
        wait(lambda: diagnostic().get('catalog_popup_visible') and
             any(w['role'] == 'shell' and w['popup_count'] > 0 for w in state()['windows']), 'native Launcher popup')
        accessibility.node('Applications', 'dialog')
        return accessibility.node('Search applications', 'text', focused=True)

    def speak_pointer_entry():
        nonlocal stage
        stage = 'Orca reads the focused search field after pointer entry'
        checkpoint = orca.checkpoint()
        event_mark = catalog_event_mark()
        search_field = open_directory()
        record('Orca speaks the focused search field after an authenticated pointer opening',
               search_focus=focus_receipt(search_field, event_mark),
               speech=orca.hear(checkpoint, 'Search applications'))

    def search(value, atspi=False):
        node = accessibility.node('Search applications', 'text')
        if atspi:
            assert accessibility.request('set_text', path=node['path'], text=value) is True
        else:
            if 'focused' not in node['states']:
                assert accessibility.request('focus', path=node['path']) is True
            ev('key', 'ctrl+a')
            ev('type', '--clearmodifiers', '--', value)
        wait(lambda: diagnostic().get('catalog_query') == value, 'actual search result filtering')
        wait(lambda: accessibility.node('Search applications', 'text').get('text') == value, 'AT-SPI reads real query')

    def snapshot(name):
        nodes = accessibility.snapshot()
        (run/(name+'.json')).write_text(json.dumps(nodes, ensure_ascii=False, indent=2)+'\n')
        return nodes

    def returned(suffix, on_focus=None):
        nonlocal expected_text
        wait(lambda: not diagnostic().get('catalog_popup_visible') and note()['active'], 'original application focus')
        assert note_text() == expected_text
        if on_focus:
            on_focus()
        ev('key', 'ctrl+End')
        ev('type', '--clearmodifiers', '--', suffix)
        expected_text += suffix
        wait(lambda: note_text() == expected_text, 'actual original editor input after close')

    def exercise_orca_catalog_feedback():
        nonlocal stage
        stage = 'Orca reports empty results and an unavailable launch without losing search focus'
        empty_mark = orca.checkpoint()
        event_mark = catalog_event_mark()
        search('Private fixture with no application match')
        wait(lambda: not diagnostic()['filtered_catalog'], 'actual empty search')
        empty = orca.hear(empty_mark, 'No applications found')
        empty_event = catalog_feedback('No applications found', event_mark)
        accessibility.node('Search applications', 'text', focused=True)
        search('A11y Retry')
        failed = wait(lambda: (row := launcher_result()) and row.get('launch_blocked') and row,
                      'application preflight reports a missing executable')
        checkpoint = orca.checkpoint()
        event_mark = catalog_event_mark()
        ev('key', 'Return')
        failure = 'A11y Retry. Unavailable. '+failed['detail']
        unavailable = orca.hear(checkpoint, failed['detail'])
        failure_event = catalog_feedback(failure, event_mark)
        # An Announcement and a cached notification role can both cause
        # speech even when AT-SPI sent just one Announcement.
        empty['synthesis'] = orca.single_synthesis(empty_mark, 'No applications found')
        assert launch() is None
        accessibility.node('Search applications', 'text', focused=True)
        record('Orca speaks no-results and failed launch status while the query remains editable',
               empty=empty, unavailable=unavailable, empty_event=empty_event, failure_event=failure_event)

        stage = 'Orca repeats the unavailable reason when the focused result is retried'
        checkpoint = orca.checkpoint()
        ev('key', 'Down')
        accessibility.node('A11y Retry', 'list item', focused=True, selected=True)
        orca.hear(checkpoint, 'A11y Retry')
        attempts = []
        for _ in range(2):
            checkpoint = orca.checkpoint()
            event_mark = catalog_event_mark()
            ev('key', 'Return')
            speech = orca.hear(checkpoint, failed['detail'])
            attempts.append(dict(speech=speech, feedback=catalog_feedback(failure, event_mark)))
            accessibility.node('A11y Retry', 'list item', focused=True, selected=True)
            assert launch() is None
        record('Orca repeats the reason for each attempt without moving result focus', attempts=attempts)
        ev('key', 'Up')
        accessibility.node('Search applications', 'text', focused=True)

        stage = 'live repair withdraws the failure and a fresh keyboard action runs the original entry'
        install_fixture_entry(run/'catalog', fixture_id, 'A11y Retry',
            [str(product/'.local/venv/bin/python'), str(product/'tests/clients/launcher_probe.py')],
            visible=True, app_ids=['org.luma.LauncherProbe'])
        wait(lambda: (row := launcher_result()) and not row['launch_blocked'], 'the open query receives the repaired entry')
        wait(lambda: accessibility.find(failure) is None, 'stale failure feedback is withdrawn')
        assert accessibility.node('Search applications', 'text', focused=True)['text'] == 'A11y Retry'
        checkpoint = orca.checkpoint()
        ev('key', 'Down')
        accessibility.node('A11y Retry', 'list item', focused=True, selected=True)
        spoken = orca.hear(checkpoint, 'A11y Retry')
        ev('key', 'Return')
        client = wait(lambda: (window := fixture_window()) and window['active'] and window['buffer'] and window,
                      'the repaired desktop ID maps a real window and receives focus')
        own(client['pid'])
        wait(lambda: not diagnostic().get('catalog_popup_visible'), 'a successful launch closes the directory')
        ev('type', '--clearmodifiers', '--', 'orca-keyboard-retry')
        wait(lambda: probe().get('windows') and probe()['windows'][0]['text'] == 'orca-keyboard-retry',
             'real keyboard input reaches the launched client')
        assert note_text() == expected_text
        record('The repaired result is spoken and launches from the same query by keyboard',
               result=spoken, window=client['id'])

    def rapid_reopen(count):
        nonlocal stage
        stage = 'rapid real Escape and immediate Launcher reopen'
        open_directory()
        shell = next(w for w in state()['windows'] if w['role'] == 'shell' and w['mapped'])
        scale = state()['outputs'][0]['scale']
        geometry = diagnostic()['switcher_ui']['buttons']['launcher']
        point = [round((shell['x']+geometry['x']+geometry['width']/2)*scale),
                 round((shell['y']+geometry['y']+geometry['height']/2)*scale)]
        rounds = []
        query = ''
        for index in range(count):
            ev('key', '--delay', 0, 'Escape')
            # The next input follows the Shell's real close notification. Do
            # not wait for app activation, a round trip or an arbitrary delay.
            wait(lambda: diagnostic().get('catalog_popup_visible') is False, 'previous popup closed')
            closed = time.monotonic_ns()
            ev('mousemove', *point, 'mousedown', 1, 'mouseup', 1)
            pressed = time.monotonic_ns()
            reopened = wait(lambda: (ui := diagnostic()).get('catalog_popup_visible') and
                            any(w['pid'] == session['shell_pid'] and w['popup_count'] > 0 for w in state()['windows'])
                            and ui, 'immediately reopened native popup')
            # Reopening selects the previous app query. A different key each
            # time distinguishes replacement from a lost key or an append.
            assert reopened['catalog_query'] == query
            query = 'xy'[index % 2]
            ev('type', '--delay', 0, '--', query)
            wait(lambda: diagnostic().get('catalog_query') == query, 'new popup receives actual key')
            assert diagnostic().get('catalog_popup_visible') and note_text() == expected_text
            rounds.append(dict(round=index+1, closed_observed_ns=closed, click_sent_ns=pressed,
                               input_observed_ns=time.monotonic_ns(), query=query))
        actual = accessibility.node('Search applications', 'text', focused=True)
        assert actual['text'] == query
        snapshot('rapid-reopen-final')
        record('rapid Escape/reopen cycles keep each native popup alive and route actual keys only to its search',
               iterations=count, rounds=rounds, search=actual)
        stage = 'actual editor after rapid reopen cycles'
        ev('key', 'Escape')
        returned(f'-rapid{count}')
        record('the final rapid popup closes back to a genuinely editable original Notes window', text=expected_text)

    try:
        environment = os.environ.copy()
        for key in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'DBUS_STARTER_ADDRESS',
                    'DBUS_STARTER_BUS_TYPE', 'AT_SPI_BUS_ADDRESS', 'SESSION_MANAGER', 'NO_AT_BRIDGE'):
            environment.pop(key, None)
        environment.update(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory',
                           GSETTINGS_SCHEMA_DIR='/usr/share/glib-2.0/schemas',
                           XDG_DATA_DIRS=str(run/'catalog'), WAYLAND_DEBUG='client')
        for index in range(12):
            install_fixture_entry(run/'catalog', f'org.luma.A11y{index:02}.desktop',
                                  f'A11y Result {index:02}', ['/bin/true'], visible=True)
        install_fixture_entry(run/'catalog', fixture_id, 'A11y Retry', [str(run/'missing-executable')],
                              visible=True, app_ids=['org.luma.LauncherProbe'])
        command += ['--with-demo', '--output-dir', str(session_dir)]
        command += ['--with-remote'] if args.remote_entry_gate_only else ['--max-output-size', '3200x2400']
        if args.with_ime:
            command.append('--with-ime')
        result['session_command'] = command
        result['host_packages'] = subprocess.check_output(['dpkg-query', '-W', '-f=${Package}\t${Version}\n',
            'at-spi2-core', 'libatspi2.0-0', 'gsettings-desktop-schemas', 'dbus', 'libglib2.0-0'], text=True)
        with (run/'supervisor.log').open('wb') as log:
            supervisor = subprocess.Popen(command, cwd=product, env=verifier_session_env(environment), stdout=log,
                                          stderr=subprocess.STDOUT, start_new_session=True)
        own(supervisor.pid)
        wait(lambda: (session_dir/'session.json').exists() or supervisor.poll() is not None, 'session manifest', 40)
        if supervisor.poll() is not None:
            raise RuntimeError('Session exited before readiness')
        session = read(session_dir/'session.json')
        assert session['display'] != ':1'
        descendants(supervisor.pid)
        result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
        result['running_compositor_sha256'] = digest(Path(f'/proc/{session["compositor_pid"]}/exe'))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if bundle:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/bundle['profile']/'luma-compositor')
            assert result['compositor_build']['profile'] == bundle['profile']
            assert result['running_compositor_sha256'] == result['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        result['running_qt_mappings'] = [qt_mapping(session[key], session['qt_build'], product if bundle else None)
                                        for key in ('shell_pid', 'demo_pid')]
        number = session['display'].split(':')[1]
        display_paths = {path: path_identity(path) for path in
                         (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock'))}
        control = ControlClient(session['runtime'])
        if args.remote_entry_gate_only:
            remote = RemoteInput(session, session_dir, control)
        else:
            ev('windowfocus', '--sync', session['host_window'])
        wait(lambda: diagnostic().get('application_service_ready'), 'application catalog')
        # The session manifest and catalog can precede Notes' first buffer.
        editor = wait(note, 'the supervised Notes window maps before the baseline click')
        ev('mousemove', editor['x']+160, editor['y']+200, 'click', 1)
        ev('type', '--clearmodifiers', '--', expected_text)
        wait(lambda: note_text() == expected_text, 'original real editor baseline')
        accessibility = Accessibility(session, run)
        own(accessibility.process.pid)
        result['atspi_registration'] = wait(lambda: accessibility.request('locate'), 'actual Shell registration')
        descendants(supervisor.pid)

        if args.remote_entry_gate_only:
            stage = 'unauthorized Native AT opening while an authenticated RFB lease owns input'
            origin = note()
            assert diagnostic()['dock_actions']['native_accessibility'] is False and origin['active']
            before = control.request('metrics')['shell_input']['popup_authority']['accepted']
            accessibility.press('Applications', 'push button')
            accessibility.node('Applications', 'push button')
            assert not diagnostic()['catalog_popup_visible'] and note_text() == expected_text
            assert control.request('metrics')['shell_input']['popup_authority']['accepted'] == before
            if args.orca_runtime:
                stage = 'Orca registers its focus listeners'
                listeners = start_screen_reader()
                if args.orca_pointer_first:
                    speak_pointer_entry()
                    ev('key', 'Escape')
                    wait(lambda: not diagnostic().get('catalog_popup_visible') and note()['active'],
                         'pointer-opened Launcher restores the original application')
                    assert note_text() == expected_text
                    after_pointer = control.request('metrics')['shell_input']['popup_authority']
                    assert after_pointer['accepted'] == before+1
                    before = after_pointer['accepted']
                stage = 'Orca reads the Launcher after keyboard entry'
                checkpoint = orca.checkpoint()
                event_mark = catalog_event_mark()
            ev('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
            wait(lambda: diagnostic().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'authenticated Dock keyboard entry')
            if orca:
                button = accessibility.node('Applications', 'push button', focused=True)
                dock_voice = orca.hear(checkpoint, 'Applications button' if 'object:announcement' in listeners
                                       else 'Applications push button')
                dock_event = focus_receipt(button, event_mark)
                checkpoint = orca.checkpoint()
                event_mark = catalog_event_mark()
            ev('key', 'space')
            wait(lambda: diagnostic().get('switcher_ui', {}).get('catalog_popup_native_focused'),
                 'authenticated RFB opens using its real keyboard gesture')
            assert control.request('metrics')['shell_input']['popup_authority']['accepted'] == before+1
            assert 'bind_accessible_popup(' not in (session_dir/'shell.log').read_text()
            record('RFB retains its real keyboard opening while the Native AT branch has no authority')
            if orca:
                field = accessibility.node('Search applications', 'text', focused=True)
                record('Orca speaks the keyboard Launcher button and focused search field',
                       entry=dock_voice, entry_focus=dock_event,
                       speech=orca.hear(checkpoint, 'Search applications'), search_focus=focus_receipt(field, event_mark))
            ev('key', 'Escape')
            wait(lambda: not diagnostic().get('catalog_popup_visible')
                 and diagnostic().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'Escape returns to the borrowed Dock')
            ev('key', 'Escape')
            if orca and not args.orca_pointer_first:
                wait(lambda: note()['active'], 'keyboard dismissal restores Notes before the pointer opening')
                speak_pointer_entry()
                ev('key', 'Escape')
            returned('-remote-escape')
            assert note()['id'] == origin['id']
            record('authenticated Launcher dismissal returns input to the original Notes window')
            if orca:
                open_directory()
                exercise_orca_catalog_feedback()
        elif args.accessible_entry_only:
            from validation_accessible_entry import check_accessible_entry

            assert session['shell_restarts'] == 0
            wire = session_dir/'shell.log'
            if args.fresh_shell:
                # The initial pointer can already have entered the menu bar at (0, 0).
                # Keep Notes focused and inspect the new process from its first registry.
                stage = 'replace only the Shell with focus and pointer on the original Notes window'
                assert note()['active'] and note()['id'] == editor['id']
                replacement = replace_shell(crash=False)
                assert note()['active'] and note()['id'] == editor['id'] and note_text() == expected_text
                wire = session_dir/'shell-1.log'
                record('The new Shell preserves the original focused editor and its text',
                       **replacement, origin=editor['id'], trace=wire.name)

            if args.orca_runtime:
                stage = 'private screen reader starts while Notes is focused'
                start_screen_reader()
            stage = 'explicit AT-SPI Press opens the Launcher from Notes focus'
            origin = note()
            assert origin['active'] and not diagnostic().get('catalog_popup_visible')
            assert not re.search(r'luma_shell_(?:keyboard|pointer)_v1@\d+\.input\(', wire.read_text())

            def open_accessible_popup():
                before = control.request('metrics')['shell_input']['popup_authority']
                offset = wire.stat().st_size
                button = accessibility.press('Applications', 'push button')
                wait(lambda: diagnostic().get('switcher_ui', {}).get('catalog_popup_native_focused'),
                     'AT-SPI opens the actual focused Launcher popup')
                accessibility.node('Applications', 'dialog')
                accessibility.node('Search applications', 'text', focused=True)
                with wire.open('rb') as trace:
                    trace.seek(offset)
                    protocol = trace.read().decode(errors='replace')
                binding, = re.findall(r'bind_accessible_popup\(xdg_popup@(\d+), wl_seat@(\d+), (\d+), (\d+), (\d+), (\d+)\)',
                                      protocol)
                role, seat, generation_hi, generation_lo, high, low = map(int, binding)
                assert f'xdg_popup@{role}.grab(wl_seat@{seat}, 0)' in protocol
                after = control.request('metrics')['shell_input']['popup_authority']
                assert after['accepted'] == before['accepted']+1 and after['rejected'] == before['rejected']
                return dict(button=button['path'], invocation=(high << 32) | low,
                            generation=(generation_hi << 32) | generation_lo,
                            context=int(after['context_counter']), role=role)

            speech_start = orca.checkpoint() if orca else None
            first = open_accessible_popup()
            assert note_text() == expected_text
            record('AT-SPI Press without a physical gesture opens the exact native Launcher popup',
                   opening=first, origin=origin['id'])
            if orca:
                record('Orca speaks the focused search field after the first AT-SPI opening',
                       speech=orca.hear(speech_start, 'Search applications'))
            stage = 'AT-SPI search and close restores the original client'
            search('A11y Result 04', atspi=True)
            accessibility.node('A11y Result 04', 'list item')
            if orca:
                stage = 'Orca reads search result and close control reached with the keyboard'
                checkpoint = orca.checkpoint()
                ev('key', 'Down')
                accessibility.node('A11y Result 04', 'list item', focused=True, selected=True)
                spoken_result = orca.hear(checkpoint, 'A11y Result 04')
                checkpoint = orca.checkpoint()
                ev('key', 'Tab')
                next_control = wait(lambda: accessibility.find('Application actions', 'push button', focused=True)
                                    or accessibility.find('Close applications', 'push button', focused=True),
                                    'the next real Launcher control receives focus')
                spoken_actions = None
                if next_control['name'] == 'Application actions':
                    spoken_actions = orca.hear(checkpoint, 'Application actions')
                    checkpoint = orca.checkpoint()
                    ev('key', 'Tab')
                accessibility.node('Close applications', 'push button', focused=True)
                spoken_close = orca.hear(checkpoint, 'Close applications')
                record('Orca speaks the selected application and the close button',
                       result=spoken_result, actions=spoken_actions, close=spoken_close)
                checkpoint = orca.checkpoint()
                ev('key', 'space')

                def speak_return():
                    record('Orca speaks the original Notes window after Launcher closes',
                           speech=orca.hear(checkpoint, 'Luma Notes'))

                returned('-accessible-close', speak_return)
            else:
                accessibility.press('Close applications', 'push button')
                returned('-accessible-close')
            assert note()['id'] == origin['id']
            record('AT-SPI search and close give real keyboard input back to the original Notes window')
            stage = 'a second native AT-SPI opening has its own focus and accepts Escape'
            second = open_accessible_popup()
            assert second['generation'] == first['generation'] and second['invocation'] > first['invocation']
            assert second['context'] > first['context']
            ev('key', 'Escape')
            returned('-accessible-escape')
            assert note()['id'] == origin['id']
            record('fresh AT-SPI Press opens again and Escape restores the same application', opening=second)
            stage = 'a fresh native AT-SPI opening launches the selected application'
            third = open_accessible_popup()
            assert third['invocation'] > second['invocation'] and third['context'] > second['context']
            search('System Settings', atspi=True)
            accessibility.press('System Settings', 'list item')
            settings = wait(lambda: next((w for w in state()['windows'] if w['app_id'] == 'org.luma.Settings'
                                          and w['active'] and w['mapped'] and w['buffer']), None),
                            'the original selected Settings application maps and receives focus')
            assert not diagnostic()['catalog_popup_visible'] and note_text() == expected_text
            record('AT-SPI opens, searches and launches Settings through the original popup context',
                   opening=third, settings=settings['id'])
            stage = 'native Launcher roles from the initial AT-SPI opening through Settings launch'
            record('The first popup needs no cached input and every opening has its own context',
                   shell_pid=session['shell_pid'], trace=wire.name,
                   wire=check_accessible_entry(wire.read_text(), [first, second, third]))
            if orca:
                stage = 'Orca reads the keyboard Launcher entry and search field from Settings'
                checkpoint = orca.checkpoint()
                ev('key', 'Super_L+F6')
                wait(lambda: diagnostic().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'actual Dock entry')
                accessibility.node('Applications', 'push button', focused=True)
                spoken_entry = orca.hear(checkpoint, 'Applications')
                checkpoint = orca.checkpoint()
                ev('key', 'space')
                accessibility.node('Search applications', 'text', focused=True)
                spoken_search = orca.hear(checkpoint, 'Search applications')
                record('Orca speaks the keyboard Launcher entry and the focused search field',
                       entry=spoken_entry, search=spoken_search)

                exercise_orca_catalog_feedback()
        elif args.rapid_reopen_only:
            rapid_reopen(args.rapid_reopen_only)
        else:
            stage = 'named popup and actual keyboard selection'
            open_directory()
            search('A11y Result')
            accessibility.node('Application results', 'list')
            ev('key', 'Down')
            first = accessibility.node('A11y Result 00', 'list item', focused=True, selected=True)
            assert 'selectable' in first['states'] and any(a[0] == 'Press' for a in first['actions'])
            ev('key', 'Down')
            accessibility.node('A11y Result 01', 'list item', focused=True, selected=True)
            ev('key', 'End')
            last = accessibility.node('A11y Result 11', 'list item', focused=True, selected=True)
            container = accessibility.node('Application results', 'list')
            assert last['rect'][1] >= container['rect'][1] and last['rect'][1]+last['rect'][3] <= container['rect'][1]+container['rect'][3]
            ev('key', 'Home')
            accessibility.node('A11y Result 00', 'list item', focused=True, selected=True)
            ev('key', 'Up')
            accessibility.node('Search applications', 'text', focused=True)
            ev('key', 'Tab')
            accessibility.node('A11y Result 00', 'list item', focused=True, selected=True)
            stage = 'Tab and Backtab traverse the selected result, actions and close in opposite orders'
            ev('key', 'Tab')
            actions = accessibility.node('Application actions', 'push button', focused=True)
            assert any(action[0] == 'Press' for action in actions['actions'])
            ev('key', 'Tab')
            accessibility.node('Close applications', 'push button', focused=True)
            ev('key', 'shift+Tab')
            previous = accessibility.node('Application actions', 'push button', focused=True)
            assert (previous['service'], previous['path']) == (actions['service'], actions['path'])
            ev('key', 'shift+Tab')
            accessibility.node('A11y Result 00', 'list item', focused=True, selected=True)
            nodes = snapshot('navigation')
            tree = popup_subtree(nodes)
            assert tree
            assert not any(n.get('role') == 'label' and n.get('name', '').startswith('A11y Result')
                           for n in tree)
            assert note_text() == expected_text
            record('real AT-SPI named dialog/list, focus/selection and Press actions follow keyboard navigation and scrolling',
                   first=first, last=last, actions=actions)

            stage = 'empty search and no unintended launch'
            before = read(session_dir/'application-service-state.json')['launches']
            search('No match in the private fixture')
            wait(lambda: any(n.get('role') in ('label', 'notification') and n.get('name') == 'No applications found'
                             for n in popup_subtree(accessibility.snapshot())), 'readable empty status in the actual popup tree')
            ev('key', 'Return')
            ev('key', 'Tab')
            accessibility.node('Close applications', 'push button', focused=True)
            ev('key', 'shift+Tab')
            accessibility.node('Search applications', 'text', focused=True)
            assert read(session_dir/'application-service-state.json')['launches'] == before
            record('empty results expose a readable status, preserve keyboard navigation and cannot launch a stale result')

            stage = 'unavailable item, reason announcement and Escape focus return'
            search('A11y Retry')
            failed = wait(lambda: (row := launcher_result()) and row.get('launch_blocked') and row,
                          'application preflight reports a missing executable')
            ev('key', 'Down')
            event_mark = catalog_event_mark()
            ev('key', 'Return')
            row = accessibility.node('A11y Retry', 'list item', focused=True, selected=True)
            assert 'Unavailable' in row['description'] and 'executable' in row['description']
            assert any(a[0] == 'Press' for a in row['actions'])
            feedback = catalog_feedback('A11y Retry. Unavailable. '+failed['detail'], event_mark)
            assert launch() is None
            snapshot('retryable-failure')
            ev('key', 'Escape')
            returned('-escape')
            record('unavailable launch announces its reason through AT-SPI, preserves its Press action and Escape restores editable text',
                   text=expected_text, feedback=feedback)

            stage = 'AT-SPI retry starts a real editable application'
            open_directory()
            search('A11y Retry', atspi=True)
            assert launcher_result()['launch_blocked']
            install_fixture_entry(run/'catalog', fixture_id, 'A11y Retry',
                [str(product/'.local/venv/bin/python'), str(product/'tests/clients/launcher_probe.py')],
                visible=True, app_ids=['org.luma.LauncherProbe'])
            wait(lambda: (candidate := launcher_result()) and not candidate['launch_blocked'],
                 'the open accessible search receives the repaired entry')
            assert launch() is None and diagnostic()['catalog_popup_visible']
            action = accessibility.press('A11y Retry', 'list item')
            started = wait(lambda: (row := launch()) and row['state'] == 'running' and row['window_ids'] and row,
                           'AT-SPI retry actually maps a window')
            own(started['pid'])
            wait(lambda: not diagnostic().get('catalog_popup_visible'), 'successful retry closes directory')
            ev('type', '--clearmodifiers', '--', 'real-accessible-retry')
            wait(lambda: probe().get('windows') and probe()['windows'][0]['text'] == 'real-accessible-retry',
                 'real launched client text')
            assert note_text() == expected_text
            record('AT-SPI EditableText and Press retry the same desktop ID into a real application with actual text input', action=action, pid=started['pid'], probe=probe())

            stage = 'AT-SPI Show and Close actions'
            open_directory()
            search('Luma Notes', atspi=True)
            accessibility.press('Luma Notes', 'list item')
            returned('-show')
            open_directory()
            accessibility.press('Close applications', 'push button')
            returned('-close')
            record('AT-SPI Show and Close act on real applications and preserve subsequent editor input', text=expected_text)

            stage = 'external click overrides popup return target'
            if not any(w['active'] and w['id'] == started['window_ids'][0] for w in state()['windows']):
                activate_window(control, session_dir, started['window_ids'][0], ev)
            wait(lambda: any(w['active'] and w['id'] == started['window_ids'][0] for w in state()['windows']), 'fixture origin')
            open_directory()
            editor = note()
            # A fixed Notes-local point can be covered by the newly launched
            # foreground client. Read the real text area and exclude every
            # other visible window, as well as the actual native popup.
            try:
                assert accessibility.request('retarget', pid=editor['pid'])
                text_node = accessibility.node('Note text', 'text')
                note_frame = accessibility.node(editor['title'], 'frame')
            finally:
                assert accessibility.request('retarget', pid=session['shell_pid'])
            hit_state = state()
            shell = next(w for w in hit_state['windows'] if w['role'] == 'shell' and w['mapped'])
            shell_frame = accessibility.node(shell['title'], 'frame')
            popup = accessibility.node('Applications', 'dialog')

            def global_rect(node, frame, window):
                x, y, width, height = node['rect']
                fx, fy, _, _ = frame['rect']
                return [window['x'] + x - fx, window['y'] + y - fy, width, height]

            text_rect = global_rect(text_node, note_frame, editor)
            blocked = covering_rects(hit_state['windows'], editor['id'])
            blocked.append(global_rect(popup, shell_frame, shell))
            point = visible_point(text_rect, blocked)
            result['outside_click'] = dict(state=hit_state, text_rect=text_rect,
                blocked_rects=blocked, point=point, text_node=text_node, note_frame=note_frame,
                popup=popup, shell_frame=shell_frame)
            capture(session['display'], session['xauthority'], run/'outside-click-before.png')
            save()
            assert point is not None, 'No visible unoccluded Notes text area outside the popup'
            scale = hit_state['outputs'][0]['scale']
            ev('mousemove', round(point[0]*scale), round(point[1]*scale), 'click', 1)
            returned('-outside')
            record('an actual outside click retains its new application target instead of restoring the old popup origin', text=expected_text)

            stage = 'minimized original target invalidates popup return'
            origin = fixture_window()
            activate_window(control, session_dir, origin['id'], ev)
            wait(lambda: fixture_window()['active'], 'fixture before minimize')
            original_probe = probe()
            open_directory()
            command_path = session_dir/'applications'/launch()['instance']/'command.json'
            temporary = command_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(command='layout', layout='minimize',
                                                 sequence=original_probe['command_sequence'] + 1)))
            temporary.replace(command_path)
            wait(lambda: fixture_window()['minimized'], 'original target really minimized')
            ev('key', 'Escape')
            wait(lambda: not diagnostic().get('catalog_popup_visible'), 'popup closes after origin minimized')
            after_minimize = state()
            target = next(w for w in after_minimize['windows'] if w['id'] == origin['id'])
            assert target['minimized'] and not target['active'] and not target['visible']
            assert note_text() == expected_text and probe()['windows'] == original_probe['windows']
            click_note('-minimized-origin')
            assert fixture_window()['minimized']
            record('closing a popup cannot revive its minimized origin; one explicit Notes click remains editable',
                   origin=origin['id'], after_close=after_minimize, text=expected_text)

            stage = 'destroyed original target invalidates popup return'
            activate_window(control, session_dir, origin['id'], ev)
            wait(lambda: fixture_window()['active'] and not fixture_window()['minimized'], 'fixture before destroy')
            open_directory()
            assert process_start(origin['pid']) == owned[origin['pid']][0]
            signal.pidfd_send_signal(owned[origin['pid']][1], signal.SIGTERM)
            wait(lambda: not any(w['id'] == origin['id'] for w in state()['windows']), 'original target destroyed')
            ev('key', 'Escape')
            wait(lambda: not diagnostic().get('catalog_popup_visible'), 'popup closes after origin destroyed')
            after_destroy = state()
            assert not any(w['id'] == origin['id'] for w in after_destroy['windows'])
            assert note_text() == expected_text
            click_note('-destroyed-origin')
            record('closing after the original client exits cannot target its removed window; real Notes input still works',
                   origin=origin['id'], pid=origin['pid'], after_close=after_destroy, text=expected_text)

            stage = 'Shell loss discards the old popup identity and return intent'
            wait(lambda: launch()['state'] in ('exited', 'failed'), 'old fixture lifetime ended')
            open_directory()
            search('A11y Retry', atspi=True)
            accessibility.press('A11y Retry', 'list item')
            fresh = wait(lambda: (row := launch()) and row['pid'] != origin['pid']
                         and row['state'] == 'running' and row['window_ids'] and row, 'fresh fixture before Shell loss')
            own(fresh['pid'])
            wait(lambda: not diagnostic().get('catalog_popup_visible'), 'fresh fixture launch closes directory')
            ev('type', '--clearmodifiers', '--', 'restart-origin-keeps-text')
            wait(lambda: probe().get('windows') and probe()['windows'][0]['text'] == 'restart-origin-keeps-text',
                 'fresh fixture actual text before Shell loss')
            fresh_window = fixture_window()
            fresh_probe = probe()
            open_directory()
            replacement = replace_shell(crash=True)
            assert note_text() == expected_text and probe() == fresh_probe
            click_note('-shell-restart')
            open_directory()
            accessibility.press('Close applications', 'push button')
            returned('-new-popup')
            assert probe() == fresh_probe
            record('Shell replacement removes the old popup identity; a new popup returns only to its new real origin',
                   **replacement, old_origin=fresh_window['id'], text=expected_text)

            for scale in (1.5, 2):
                stage = f'native scale {scale}'
                change = control.request('configure_output', width=800, height=600, scale=scale)
                assert change['status'] == 'accepted'
                wait(lambda: state()['outputs'][0]['configuration_id'] == change['configuration_id'], 'scaled output')
                open_directory()
                search('A11y Result')
                ev('key', 'Down')
                ev('key', 'End')
                selected = accessibility.node('A11y Result 11', 'list item', focused=True, selected=True)
                frame = control.request('metrics')['rendered_frames']
                ev('mousemove', 0, 0)
                wait(lambda: control.request('metrics')['rendered_frames'] > frame, 'actual scaled presentation')
                capture(session['display'], session['xauthority'], run/f'launcher-{scale}x.png', session['host_window'])
                ev('key', 'Escape')
                returned(f'-scale{scale}')
                record(f'native {scale}x keeps the selected result reachable and returns actual text input', selected=selected, text=expected_text)

            if args.with_ime:
                result['ime_pid'] = session['ime_pid']
                assert process_start(session['ime_pid'])
                for closing in ('escape', 'accessible-close'):
                    stage = f'fresh Fcitx composition after {closing}'
                    open_directory()
                    if closing == 'escape':
                        ev('key', 'Escape')
                    else:
                        accessibility.press('Close applications', 'push button')
                    returned('-ime-'+closing)
                    wait(lambda: state()['input_method_connected'] and state()['input_method_keyboard_grabbed']
                         and read(session_dir/'qt-ime.json').get('focused'), 'returned editor has a real Fcitx grab')
                    ev('key', 'ctrl+space')
                    ev('type', '--delay', 15, '--', 'nihao')
                    wait(lambda: read(session_dir/'qt-ime.json').get('preedit', '').replace(' ', '') == 'nihao',
                         'real Latin keys produce Fcitx preedit after popup close')
                    preedit = read(session_dir/'qt-ime.json')
                    assert preedit['text'] == expected_text
                    ev('key', 'space')
                    expected_text += '你好'
                    wait(lambda: note_text() == expected_text and not read(session_dir/'qt-ime.json').get('preedit'),
                         'exact Chinese commit after popup close')
                    ev('key', 'ctrl+space')
                    ev('type', '--clearmodifiers', '--', '-latin')
                    expected_text += '-latin'
                    wait(lambda: note_text() == expected_text, 'Latin input restored after actual Chinese commit')

                    def drained():
                        metrics = control.request('metrics')
                        return metrics if (metrics['ime_gate']['pending_keys'] == metrics['ime_gate']['suppressed_keys']
                                           == metrics['keyboard_pressed_count'] == 0 and not metrics['keyboard_ctrl']) else None

                    metrics = wait(drained, 'IME and physical keys drained after fresh composition')
                    record(f'{closing} restores fresh real Fcitx preedit, exact Chinese commit and Latin input',
                           preedit=preedit, text=expected_text, metrics=metrics)
        result['final_text'] = expected_text
        result['passed'] = True
    except BaseException:
        result.update(passed=False, failed_stage=stage, error=traceback.format_exc())
        if accessibility:
            result['last_accessible_nodes'] = accessibility.last
        if control:
            try:
                result['failure_state'] = state()
            except Exception:
                pass
        print(result['error'], flush=True)
    finally:
        if orca:
            result['orca_cleanup'] = orca.close()
            result['passed'] &= result['orca_cleanup']
        if accessibility:
            try:
                accessibility.close()
            except (OSError, subprocess.TimeoutExpired) as error:
                result['cleanup_atspi_error'] = str(error)
        if control:
            if remote:
                try:
                    remote.close(control)
                except (AssertionError, OSError, RuntimeError) as error:
                    result.update(passed=False, cleanup_rfb_error=str(error))
            control.close()
        if supervisor:
            descendants(supervisor.pid)
        if session and session['session_pid'] in owned:
            try:
                signal.pidfd_send_signal(owned[session['session_pid']][1], signal.SIGTERM)
            except ProcessLookupError:
                pass
        elif supervisor and supervisor.poll() is None:
            supervisor.terminate()
        if supervisor:
            try:
                supervisor.wait(timeout=15)
            except subprocess.TimeoutExpired:
                result['cleanup_supervisor_timeout'] = True
        for pid, (start, fd) in owned.items():
            if process_start(pid) == start:
                try:
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic()+3
        while time.monotonic() < deadline and any(process_start(pid) == start
                                                for pid, (start, fd) in owned.items()):
            time.sleep(.05)
        forced = []
        for pid, (start, fd) in owned.items():
            if live_process(pid, start):
                forced.append(pid)
                signal.pidfd_send_signal(fd, signal.SIGKILL)
        if forced:
            time.sleep(.1)
        survivors = []
        for pid, (start, fd) in owned.items():
            if live_process(pid, start):
                survivors.append(pid)
            os.close(fd)
        result['cleanup'] = dict(live_owned_survivors=survivors, forced_kill=forced,
            runtime_gone=not session or not Path(session['runtime']).exists(),
            display_paths_gone=not any(identity is not None and path_identity(path) == identity
                                      for path, identity in display_paths.items()),
            reference_unchanged=references == {str(pid): process_start(pid) for pid in (4011, 4870)}
                and reference_display == {path: (Path(path).stat().st_dev, Path(path).stat().st_ino)
                                          for path in reference_display if Path(path).exists()})
        if bundle:
            record_bundle_seal(result, releases.store, bundle_name, product, bundle)
        result['source_end_sha256'] = source_hashes(args.orca_runtime, product)
        result['source_unchanged'] = result['source_end_sha256'] == result['source_sha256']
        result['qt_library_unchanged'] = all(digest(Path(path)) == expected
            for mapping in result.get('running_qt_mappings', []) for path, expected in mapping['library_sha256'].items())
        result['passed'] = (result['passed'] and result['source_unchanged'] and not survivors and not forced
                           and result['qt_library_unchanged']
                           and not result.get('cleanup_supervisor_timeout') and not result.get('cleanup_atspi_error') and all(
            result['cleanup'][key] for key in ('runtime_gone', 'display_paths_gone', 'reference_unchanged'))
                           )
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        (run/'atspi-probe-source.py').write_bytes((ROOT/'tests/clients/atspi_probe.py').read_bytes())
        save()
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
