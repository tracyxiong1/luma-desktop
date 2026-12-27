#!/usr/bin/env python3
"""Real native W09 input checks in one owned Xvfb/Wayland/Fcitx session.

The modal protocol fixture records focus and input. Its WAYLAND_DEBUG log
also shows which Shift events reached the client while Super was consumed.
This is functional software-rendering evidence, not a GPU/performance result.
"""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import verifier_session_env, wait
from validation_dock import activate_window_menu
from validation_launch import build_fixture, launch_fifo_fixture
from validation_remote import _transport
from validation_switcher import cross_workspace_focus
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
WIRE_KEY = re.compile(r"wl_keyboard(?:@|#)\d+\.key\(\d+,\s*\d+,\s*(\d+),\s*([01])\)")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def source_hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'scripts/run-session.sh', ROOT/'scripts/run-session.py', ROOT/'scripts/env.sh',
             ROOT/'scripts/application_model.py', ROOT/'scripts/application_service.py',
             ROOT/'scripts/application_process.py', ROOT/'scripts/desktop_catalog.py',
             ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py',
             ROOT/'scripts/validation_dock.py', ROOT/'scripts/validation_launch.py',
             ROOT/'scripts/validation_shell_supervision.py', ROOT/'tests/clients/stdin_fixture.py',
             ROOT/'scripts/validation_remote.py', ROOT/'scripts/verify-remote-input-integration.py',
             ROOT/'scripts/verify-remote-input.py',
             ROOT/'scripts/x11_test_client.py', ROOT/'scripts/capture.py',
             ROOT/'scripts/validation_switcher.py', ROOT/'scripts/verify-window-overview.py',
             ROOT/'scripts/verify-session-profile.py',
             ROOT/'scripts/qt_runtime.py', ROOT/'tests/clients/modal_protocol.c',
             ROOT/'tests/clients/gtk_probe.py', ROOT/'shell/main.py', ROOT/'shell/Shell.qml',
             ROOT/'shell/Probe.qml', ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def path_identity(path):
    try:
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_uid]
    except FileNotFoundError:
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product = ROOT
    profile = args.profile
    launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', profile]
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(name)
        profile = manifest['profile']
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    run = (args.output_dir or ROOT/'.local/verification'/
           f'switcher-input-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    build = ROOT/'.local'/('build-'+run.name)
    result = dict(scope='native application/window switcher with both modifier orders',
                  gpu_validation=False, checks=[], source_sha256=source_hashes(),
                  limitations=['US layout; native clients only; no browser shortcut delivery claim',
                               'No stalled-IME/client fault injection or complete third-party matrix'])
    if args.installed_bundle:
        result['installed_bundle'] = dict(name=name, commit=manifest['commit'], profile=profile,
                                          payload_sha256=manifest['payload']['sha256'])
    references = _transport.reference_processes()
    process = fixture = control = host_peer = session = None
    supervisor_fd = None
    display_paths = {}
    held = set()
    sequence = 0
    current_check = 'build and private session startup'

    def save():
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        save()
        print(name, flush=True)

    try:
        binary, protocols = build_fixture(build)
        result.update(client_sha256=digest(binary), protocol_sha256=protocols)
        # run-session creates its own output directory with exist_ok=False.
        with (build/'launcher.log').open('wb') as log:
            process = subprocess.Popen([*launcher, '--with-demo', '--with-gtk', '--with-ime',
                                        '--output-dir', str(run)], cwd=ROOT,
                                       env=verifier_session_env(), stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError('Private session exited before readiness; see '+str(build/'launcher.log'))
            return (run/'session.json').exists()
        wait(ready, 'private switcher session', 45)
        session = read_json(run/'session.json')
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      ime_versions=session['ime_versions'], reference_process_start=references)
        running_exe = Path('/proc', str(session['compositor_pid']), 'exe')
        assert running_exe.resolve(strict=True) == (product/'target'/profile/'luma-compositor').resolve(strict=True)
        result['running_compositor_sha256'] = digest(running_exe)
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert session['compositor_build']['sha256'] == args.expected_compositor_sha256
        assert session['display'] != ':1'
        supervisor_fd = os.pidfd_open(session['session_pid'])
        number = session['display'].split(':', 1)[1].split('.', 1)[0]
        for path in (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        control = ControlClient(session['runtime'])

        def state():
            return control.state()['state']

        def metrics():
            return control.request('metrics')

        def client():
            assert fixture.poll() is None, 'Native fixture has exited'
            return read_json(run/'protocol.json')

        def command(line):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((line+'\n').encode()); fixture.stdin.flush()
            wait(lambda: client().get('sequence') == sequence, 'native fixture '+line)

        def wire():
            return [[int(key), int(down)] for key, down in WIRE_KEY.findall(wire_log.read_text())]

        def window(identity):
            return next((w for w in state()['windows'] if w['id'] == identity and w['mapped']), None)

        def raw(index):
            return next((w for w in state()['windows'] if w['title'] == f'Luma Protocol {index}'
                         and w['mapped'] and w['buffer'] and w['buffer']['width']), None)

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
            subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        def down(key):
            ev('keydown', key); held.add(key)

        def up(key):
            ev('keyup', key); held.discard(key)

        def tap(key):
            down(key); up(key)

        def clean_keys():
            def clean():
                value = metrics()
                gate, system = value['ime_gate'], value['system_keys']
                return (value['keyboard_pressed_count'] == gate['pending_keys'] == gate['suppressed_keys']
                        == system['physical_keys'] == system['consumed_keys'] == system['pending_prefix'] == 0
                        and not system['gesture'] and not system['passthrough'] and value)
            return wait(clean, 'seat, IME and system gesture keys cleared', 5)

        def activate(identity, raw_index=None):
            activate_window_menu(control, run, identity, ev)
            wait(lambda: window(identity) and window(identity)['active'], 'actual active window')
            if raw_index is not None:
                wait(lambda: client().get('keyboard') == raw_index, 'native keyboard.enter')

        def stable_windows():
            fields = ('id', 'active', 'minimized', 'visible', 'x', 'y', 'width', 'height')
            return [{key: w[key] for key in fields} for w in state()['windows'] if w['role'] == 'application']

        def unchanged(before, wire_count):
            deadline = time.monotonic()+.25
            while time.monotonic() < deadline:
                assert stable_windows() == before, (before, stable_windows())
                assert len(wire()) == wire_count, wire()[wire_count:]
                time.sleep(.025)

        def switcher():
            return state()['switcher']

        def selected():
            value = switcher()
            return next(entry for entry in value['entries'] if entry['id'] == value['selected'])

        def begin(mode='applications', reverse=False, *, shift_first=False):
            if reverse and shift_first:
                down('Shift_L')
            down('Super_L')
            if reverse and not shift_first:
                down('Shift_L')
            tap('Tab' if mode == 'applications' else 'grave')
            value = wait(lambda: (s := switcher())['active'] and s, 'real shortcut preview')
            assert value['keyboard'] and value['mode'] == mode
            return value

        def cancel():
            tap('Escape')
            wait(lambda: not switcher()['active'], 'Escape cancellation')
            for key in list(held):
                up(key)
            clean_keys()

        def pair_check(events):
            assert events, 'No raw wl_keyboard.key events were observed'
            assert Counter(key for key, down_ in events if down_) == Counter(key for key, down_ in events if not down_), events

        fixture = launch_fifo_fixture(control, session, run, ev, desktop_id='org.luma.SwitcherProbe.desktop',
                                      name='Switcher Probe', argv=[binary], app_ids=['org.luma.ModalProtocol'],
                                      environment={'LUMA_MODAL_PROTOCOL_LOG': run/'protocol.json',
                                                   'WAYLAND_DEBUG': 'client'})
        result['fixture_launch'] = fixture.launch
        wire_log = run/'applications'/fixture.launch['instance']/'output.log'
        wait(lambda: raw(0), 'native protocol root')
        notes = wait(lambda: next((w for w in state()['windows'] if w['pid'] == session['demo_pid'] and w['mapped']), None), 'Notes')
        gtk = wait(lambda: next((w for w in state()['windows'] if w['pid'] == session['gtk_pid'] and w['mapped']), None), 'GTK')
        ev('windowfocus', '--sync', session['host_window'])
        command('create 1 -1 0')
        wait(lambda: raw(1), 'second native root')
        fixture.wait_for_claims(control)
        raw_app = raw(0)['application']
        assert len({raw_app, notes['application'], gtk['application']}) == 3
        activate(gtk['id']); activate(notes['id']); activate(raw(0)['id'], 0)
        tap('a')
        wait(lambda: client()['windows'][0]['keys'] == 1 and len(wire()) == 2, 'raw press/release observation')
        pair_check(wire()); clean_keys()
        record('three native applications and a registered two-root application receive real keyboard events',
               applications=[raw_app, notes['application'], gtk['application']], raw_events=wire())

        current_check = 'application MRU preview and Escape'
        before, count = stable_windows(), len(wire())
        first = begin()
        assert [e['application'] for e in first['entries']] == [raw_app, notes['application'], gtk['application']], first
        assert selected()['application'] == notes['application']
        tap('Tab'); wait(lambda: selected()['application'] == gtk['application'], 'second application candidate')
        unchanged(before, count)
        capture(session['display'], session['xauthority'], run/'application-preview.png', session['host_window'])
        cancel(); unchanged(before, count)
        record('application MRU cycles without changing focus, stacking, minimized state or client keys; Escape cancels',
               preview=first, observation_ms=250)

        current_check = 'reverse modifier ordering'
        before, count = stable_windows(), len(wire())
        begin(reverse=True)
        assert selected()['application'] == gtk['application']
        unchanged(before, count); cancel(); unchanged(before, count)
        begin(); assert selected()['application'] == notes['application']
        down('Shift_L'); tap('Tab')
        wait(lambda: selected()['application'] == raw_app, 'Shift added during preview reverses direction')
        cancel(); unchanged(before, count)
        record('Super then Shift reverses application MRU; Shift added during preview reverses the next step')

        current_check = 'Shift-first reverse preview and ordinary Shift release'
        before, count = stable_windows(), len(wire())
        begin(reverse=True, shift_first=True)
        assert selected()['application'] == gtk['application']
        wait(lambda: wire()[count:] == [[42, 1]], 'ordinary leading left Shift reaches origin')
        up('Shift_L')
        shift_pair = [[42, 1], [42, 0]]
        wait(lambda: wire()[count:] == shift_pair, 'leading Shift release reaches origin during preview')
        assert switcher()['active'] and stable_windows() == before
        cancel()
        unchanged(before, count+2)
        record('Shift before Super reverses MRU and keeps both Shift edges paired on the original focus',
               raw_events=wire()[count:])

        current_check = 'Meta release confirmation and updated MRU'
        begin(); assert selected()['application'] == notes['application']
        up('Super_L')
        wait(lambda: window(notes['id'])['active'] and not switcher()['active'] and client()['keyboard'] == -1,
             'release activates Notes and sends native keyboard.leave')
        clean_keys()
        begin(); assert selected()['application'] == raw_app
        up('Super_L')
        wait(lambda: raw(0)['active'] and client()['keyboard'] == 0, 'MRU returns to previous application')
        clean_keys()
        record('last Super release confirms actual focus; next invocation returns to the previous application')

        current_check = 'same-application roots and late trigger release'
        activate(raw(1)['id'], 1)
        before, count = stable_windows(), len(wire())
        down('Super_L'); down('grave')
        value = wait(lambda: (s := switcher())['active'] and s, 'same-application preview')
        assert value['mode'] == 'windows' and {e['window'] for e in value['entries']} == {raw(0)['id'], raw(1)['id']}
        assert selected()['window'] == raw(0)['id']
        unchanged(before, count)
        up('Super_L')
        wait(lambda: raw(0)['active'] and client()['keyboard'] == 0, 'same-app confirmed root focus')
        up('grave'); clean_keys()
        assert len(wire()) == count, wire()[count:]
        record('same-application shortcut selects only independent roots; trigger release after confirmation stays consumed')

        current_check = 'Shift-first same-application confirmation'
        count = len(wire())
        raw_input = runpy.run_path(str(ROOT/'scripts/verify-remote-input.py'))['Input']

        def record_raw_input(kind, **fields):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), kind=kind, **fields))+'\n')

        # xdotool can synthesize left Shift to obtain the right Shift keysym.
        with closing(raw_input(session['display'], session['xauthority'], record_raw_input)) as keyboard:
            keyboard.key('Shift_R', True)
            down('Super_L'); tap('grave')
            wait(lambda: switcher()['active'] and selected()['window'] == raw(1)['id'], 'right Shift before Super+grave')
            assert raw(0)['active'] and client()['keyboard'] == 0
            up('Super_L')
            wait(lambda: raw(1)['active'] and client()['keyboard'] == 1 and not switcher()['active'],
                 'confirm while the original Shift is held')
            assert metrics()['keyboard_pressed_count'] == 1
        clean_keys()
        wait(lambda: wire()[count:] == [[54, 1], [54, 0]], 'the forwarded right Shift receives its release')
        record('Shift-first same-app confirmation leaves an ordinary right Shift held until its real release',
               raw_events=wire()[count:])
        activate(raw(0)['id'], 0)

        current_check = 'both Super keys require the last release'
        count = len(wire())
        begin('windows'); assert selected()['window'] == raw(1)['id']
        down('Super_R'); up('Super_L')
        assert switcher()['active'] and raw(0)['active'] and client()['keyboard'] == 0
        up('Super_R')
        wait(lambda: raw(1)['active'] and client()['keyboard'] == 1, 'last physical Super release confirms')
        clean_keys(); assert len(wire()) == count
        record('holding both Super keys confirms only on the final release and leaks neither modifier')

        current_check = 'modal and minimized target'
        activate(raw(0)['id'], 0)
        command('create 2 0 1'); wait(lambda: raw(2) and client()['keyboard'] == 2, 'modal descendant')
        fixture.wait_for_claims(control)
        command('minimize 0')
        wait(lambda: raw(0)['minimized'] and raw(2)['minimized'], 'modal group minimized')
        activate(raw(1)['id'], 1)
        begin('windows')
        assert selected()['window'] == raw(0)['id'] and selected()['minimized']
        assert raw(0)['minimized'] and raw(2)['minimized'] and client()['keyboard'] == 1
        up('Super_L')
        wait(lambda: raw(2)['active'] and client()['keyboard'] == 2
             and not raw(0)['minimized'] and not raw(2)['minimized'], 'group restored to modal target')
        clean_keys()
        record('preview keeps a minimized root group hidden; confirmation restores it and routes focus to its modal child')

        current_check = 'selected candidate destroyed during preview'
        command('create 3 -1 0'); wait(lambda: raw(3), 'temporary candidate')
        fixture.wait_for_claims(control)
        doomed = raw(3)['id']
        activate(doomed, 3)
        activate(raw(1)['id'], 1)
        preview = begin('windows')
        assert selected()['window'] == doomed and len(preview['entries']) >= 3
        before_keys = len(wire())
        command('destroy 3')
        wait(lambda: window(doomed) is None, 'the selected native root has been destroyed')
        result['after_selected_destroy'] = dict(before=preview, retired=switcher())
        assert client()['keyboard'] == 1 and raw(1)['active']
        up('Super_L')
        clean_keys()
        result['after_selected_destroy']['after_release'] = dict(
            active=[row['id'] for row in state()['windows'] if row['active']], keyboard=client()['keyboard'])
        assert not switcher()['active'] and raw(1)['active'] and client()['keyboard'] == 1
        assert len(wire()) == before_keys
        presses = client()['windows'][1]['keys']
        tap('x')
        wait(lambda: client()['windows'][1]['keys'] == presses + 1,
             'fresh ordinary input still reaches the original window')
        clean_keys()
        record('releasing the original Super after the selected root closes keeps native focus',
               destroyed=doomed, origin=raw(1)['id'])

        current_check = 'native application fallback retains the selected application'
        command('create 3 -1 0'); wait(lambda: raw(3), 'replacement root with a new identity')
        fixture.wait_for_claims(control)
        doomed = raw(3)['id']
        activate(doomed, 3)
        activate(notes['id'])
        application_preview = begin()
        assert selected()['application'] == raw_app and selected()['window'] == doomed
        command('destroy 3')
        def surviving_entry():
            value = switcher()
            return next((entry for entry in value['entries'] if entry['id'] == value['selected']
                         and entry['application'] == raw_app and entry['window'] != doomed), None)

        remaining = wait(surviving_entry, 'same application keeps a live representative')
        assert switcher()['generation'] == application_preview['generation']
        up('Super_L')
        wait(lambda: window(remaining['window'])['active'], 'the surviving window of the chosen application gets focus')
        clean_keys()
        record('an application preview keeps its selected app when it still has another live window')

        current_check = 'ordinary modifier compatibility'
        activate(raw(1)['id'], 1)
        count = len(wire())
        down('Shift_L'); down('Super_L'); tap('x'); tap('Tab'); up('Super_L'); up('Shift_L')
        ordinary_chord = [[42, 1], [125, 1], [45, 1], [45, 0], [15, 1], [15, 0], [125, 0], [42, 0]]
        wait(lambda: wire()[count:] == ordinary_chord, 'ordinary Shift-first combination delivered in order')
        assert not switcher()['active'] and client()['keyboard'] == 1
        pair_check(wire()[count:]); clean_keys()
        record('Shift before an ordinary Super combination falls back in order and does not claim a later Tab',
               raw_events=wire()[count:])
        count = len(wire())
        down('Shift_L'); down('Super_L'); up('Shift_L'); tap('Tab'); up('Super_L')
        ordinary_chord = [[42, 1], [125, 1], [42, 0], [15, 1], [15, 0], [125, 0]]
        wait(lambda: wire()[count:] == ordinary_chord, 'releasing leading Shift flushes undecided Super first')
        assert not switcher()['active']
        clean_keys()
        record('releasing leading Shift before a trigger preserves ordinary input order', raw_events=wire()[count:])
        count = len(wire())
        down('Super_L'); tap('x'); tap('Tab'); up('Super_L')
        wait(lambda: len(wire()) >= count+6, 'ordinary Super fallback and subsequent Tab')
        assert not switcher()['active'] and client()['keyboard'] == 1
        pair_check(wire()[count:]); clean_keys()
        record('Super with an ordinary key falls back in order and cannot start W09 later in that hold', raw_events=wire()[count:])
        count = len(wire())
        tap('Super_L'); tap('Shift_L')
        wait(lambda: len(wire()) >= count+4, 'standalone modifiers delivered')
        pair_check(wire()[count:]); clean_keys()
        record('standalone Super and Shift retain paired ordinary input', raw_events=wire()[count:])

        current_check = 'bounded unresolved Super prefix'
        count = len(wire())
        down('Super_L')
        for _ in range(17):
            tap('Shift_L')
        tap('Tab'); up('Super_L')
        wait(lambda: len(wire()) >= count+38, 'bounded prefix fell back with all key pairs')
        assert not switcher()['active']
        pair_check(wire()[count:]); value = clean_keys()
        assert value['system_keys']['prefix_limit'] == 32
        record('the 32-event unresolved prefix limit falls back without lost pairs or a late switcher',
               events=len(wire())-count, system_keys=value['system_keys'])

        current_check = 'host focus loss cancels rather than confirms'
        host_peer = X11Windows(session['display'], session['xauthority'])
        other_host = host_peer.create('Luma owned switcher focus target'); host_peer.map(other_host)
        activate(raw(1)['id'], 1)
        begin(); origin = raw(1)['id']
        ev('windowfocus', '--sync', other_host)
        wait(lambda: not switcher()['active'], 'host Focus(false) cancels preview')
        value = clean_keys()
        for key in list(held):
            up(key)
        ev('windowfocus', '--sync', session['host_window'])
        assert raw(1)['active'] and client()['keyboard'] == 1
        count = client()['windows'][1]['keys']; tap('a')
        wait(lambda: client()['windows'][1]['keys'] == count+1, 'fresh key after host refocus')
        clean_keys()
        down('Super_L')
        wait(lambda: metrics()['system_keys']['pending_prefix'] == 1, 'unresolved prefix before focus loss')
        ev('windowfocus', '--sync', other_host)
        clean_keys(); up('Super_L')
        ev('windowfocus', '--sync', session['host_window'])
        assert not switcher()['active'] and raw(1)['active']
        host_peer.destroy(other_host); host_peer.close(); host_peer = None
        record('host focus loss cancels active preview and unresolved prefix before missing releases; refocus accepts fresh keys',
               origin=origin, after_loss=value['system_keys'])

        current_check = 'native Chinese preedit remains intact on preview and Escape'
        for kind, target, filename in [('qt', notes, 'qt-ime.json'), ('gtk', gtk, 'gtk-state.json')]:
            activate(target['id'])
            target = window(target['id'])
            if kind == 'gtk':
                rect = read_json(run/'gtk-geometry.json')['entry']
                x = target['x']-target['geometry_offset']['x']+rect[0]+rect[2]//2
                y = target['y']-target['geometry_offset']['y']+rect[1]+rect[3]//2
            else:
                x, y = target['x']+100, target['y']+180
            ev('mousemove', x, y, 'click', 1)
            wait(lambda: state()['input_method_keyboard_grabbed'], kind+' IME grab')
            ev('key', 'ctrl+a', 'BackSpace', 'ctrl+space')
            ev('type', '--delay', 60, '--', 'nihao')
            wait(lambda: read_json(run/filename).get('preedit', '').replace(' ', '') == 'nihao', kind+' real Pinyin')
            before = read_json(run/filename)
            begin(reverse=True, shift_first=(kind == 'qt'))
            assert window(target['id'])['active']
            assert read_json(run/filename)['preedit'] == before['preedit']
            capture(session['display'], session['xauthority'], run/(kind+'-preedit-preview.png'), session['host_window'])
            cancel()
            after = read_json(run/filename)
            assert after['preedit'] == before['preedit'] and after['text'] == before['text'], (before, after)
            assert window(target['id'])['active']
            tap('space')
            wait(lambda: read_json(run/filename).get('text') == '你好' and not read_json(run/filename).get('preedit'),
                 kind+' unchanged composition still commits')
            record(kind+' reverse preview and Escape preserve Chinese preedit; Space still commits the original phrase',
                   before=before, after=after, committed=read_json(run/filename))
            if kind == 'qt':
                ev('type', '--delay', 60, '--', 'nihao')
                wait(lambda: read_json(run/filename).get('preedit', '').replace(' ', '') == 'nihao',
                     'ordinary modifier test starts a new composition')
                tap('Shift_L')
                wait(lambda: (value := read_json(run/filename))['text'] == '你好nihao' and not value['preedit'],
                     'the original standalone Shift still toggles the input method')
                clean_keys()
                record('a standalone Shift still reaches the IME and applies its configured mode change')
            else:
                ev('key', 'ctrl+space')

        current_check = 'ordinary Shift text and pointer selection'
        activate(notes['id'])
        note = window(notes['id'])
        ev('mousemove', note['x']+100, note['y']+180, 'click', 1)
        ev('key', 'ctrl+a', 'BackSpace', 'shift+a')
        wait(lambda: read_json(run/'qt-ime.json').get('text') == 'A', 'ordinary shifted text')
        record('ordinary Shift text keeps the existing application input path', text='A')
        ev('type', '--delay', 30, '--', 'bcdef')
        wait(lambda: read_json(run/'qt-ime.json').get('text') == 'Abcdef', 'ordinary test string')
        # Probe.qml places the first line just under the integrated title bar.
        # Prove the unmodified click hits the start before testing Shift.
        first_line = (note['x'] + 25, note['y'] + 75)
        ev('mousemove', *first_line, 'click', 1)
        wait(lambda: read_json(run/'qt-ime.json').get('selection') == [0, 0], 'known first-line click position')
        ev('key', 'End')
        wait(lambda: read_json(run/'qt-ime.json').get('selection') == [6, 6], 'selection anchor at document end')
        down('Shift_L')
        # Click close to the left text inset. The exact selected glyph count is
        # toolkit/font dependent; a non-empty range ending at 6 proves Shift.
        ev('mousemove', *first_line, 'click', 1)
        up('Shift_L')
        selection = wait(lambda: (s := read_json(run/'qt-ime.json').get('selection', []))
                         and s[0] < s[1] and s[1] == 6 and s, 'ordinary Shift-click selection')
        assert not switcher()['active']
        clean_keys()
        record('ordinary Shift-click keeps the existing application pointer path', text='Abcdef', selection=selection)

        current_check = 'mapped titles change during a real same-application preview'
        command('destroy 2')
        wait(lambda: raw(2) is None and raw(0)['blocked_by'] is None, 'the earlier modal fixture has closed')
        target, origin = raw(0)['id'], raw(1)['id']
        activate(origin, 1)
        preview = begin('windows')
        assert selected()['window'] == target, preview
        order = [entry['id'] for entry in preview['entries']]
        command('title 0 更新后的草稿')
        wait(lambda: window(target)['title'] == '更新后的草稿', 'the original Wayland client publishes a new title')
        command('title 1 原窗口改名')
        wait(lambda: window(origin)['title'] == '原窗口改名', 'the unselected Wayland window publishes a new title')
        names = {target: '更新后的草稿', origin: '原窗口改名'}
        updated = wait(lambda: model if (model := switcher())['active']
                       and {entry['window']: entry['name'] for entry in model['entries']} == names else None,
                       'both candidate titles refresh in the original preview')
        assert (updated['generation'], updated['selected']) == (preview['generation'], preview['selected'])
        assert [entry['id'] for entry in updated['entries']] == order and window(origin)['active']
        presented = wait(lambda: view if (view := read_json(run/'shell-state.json').get('switcher_ui', {})).get('active')
                         and view['generation'] == preview['generation'] and view['selected'] == preview['selected']
                         and view['name'] == names[target] else None, 'the Qt switcher presents the renamed selection')
        up('Super_L')
        wait(lambda: window(target)['active'] and client()['keyboard'] == 0, 'the original renamed window receives focus')
        count = client()['windows'][0]['keys']
        tap('z')
        wait(lambda: client()['windows'][0]['keys'] == count+1, 'real input reaches the confirmed window')
        clean_keys()
        applications = begin()
        assert next(row['name'] for row in applications['entries'] if row['application'] == raw_app) == 'Switcher Probe'
        cancel()
        assert window(target)['active']
        record('live window titles update without changing the order, selected entry or confirmation target',
               before=preview, updated=updated, presented_name=presented['name'])

        current_check = 'cross-workspace confirmation sends keyboard enter only to the selected window'
        desktop = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['Desktop'](run, session, control)
        desktop.send = ev
        observed = cross_workspace_focus(desktop, command, client, target, origin)
        record('cross-desktop preview and cancellation preserve focus, and confirmation enters only the selected root',
               **observed)
        clean_keys()
        result['final_metrics'] = metrics()
        result['passed'] = True
    except (Exception, KeyboardInterrupt) as error:
        result.update(passed=False, failed_check=current_check, error=str(error), traceback=traceback.format_exc())
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
            except Exception as failure:
                result['failure_snapshot_error'] = str(failure)
        if session:
            try:
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure:
                result['capture_error'] = str(failure)
    finally:
        if session:
            # Release only keys created by this driver, on its private display.
            for key in list(held):
                try:
                    up(key)
                except Exception:
                    pass
        if host_peer:
            host_peer.close()
        if control:
            control.close()
        if fixture:
            try:
                if fixture.poll() is None:
                    fixture.stdin.write(b'quit\n'); fixture.stdin.flush(); fixture.wait(timeout=5)
                result['fixture_exit_code'] = fixture.poll()
            except (BrokenPipeError, AssertionError):
                fixture.terminate()
            finally:
                fixture.close()
        if process:
            if process.poll() is None:
                if supervisor_fd is not None:
                    try:
                        signal.pidfd_send_signal(supervisor_fd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    process.terminate()
            try:
                process.wait(timeout=20)
                result['session_exit_code'] = process.returncode
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Session supervisor did not finish within 20 seconds'
        if supervisor_fd is not None:
            os.close(supervisor_fd)
        if session:
            pids = [value for key, value in session.items() if key.endswith('_pid') and isinstance(value, int)]
            if fixture:
                pids.append(fixture.pid)
            pids.append(process.pid)
            def cleaned():
                return (not Path(session['runtime']).exists()
                        and all(not Path('/proc', str(pid)).exists() for pid in pids)
                        and all(path_identity(path) != identity for path, identity in display_paths.items()))
            deadline = time.monotonic()+2
            while not cleaned() and time.monotonic() < deadline:
                time.sleep(.02)
            result.update(cleanup=cleaned(), owned_pids=pids,
                          remaining_pids=[pid for pid in pids if Path('/proc', str(pid)).exists()],
                          remaining_owned_display_paths=[str(path) for path, identity in display_paths.items()
                                                         if path_identity(path) == identity])
        else:
            result['cleanup'] = process is None or process.poll() is not None
        result['reference_processes_unchanged'] = all(
            (_transport.identity(int(pid)) or {}).get('start_ticks') == original['start_ticks']
            for pid, original in references.items())
        result['sources_unchanged'] = source_hashes() == result['source_sha256']
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_processes_unchanged'] and result.get('fixture_exit_code') == 0)
        if build.exists() and (build/'launcher.log').exists():
            run.mkdir(parents=True, exist_ok=True)
            (run/'launcher.log').write_bytes((build/'launcher.log').read_bytes())
        save()
    print(json.dumps(dict(run=str(run), passed=result['passed'], checks=len(result['checks']),
                          failed_check=result.get('failed_check'), cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
