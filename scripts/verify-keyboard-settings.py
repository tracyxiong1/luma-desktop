#!/usr/bin/env python3
"""Save a keyboard layout through Settings and reopen the same private profile."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import stat
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from keyboard_profile import NAME, catalog
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.Settings'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--headless', action='store_true', help='change the live keymap without an X11 host')
    parser.add_argument('--rapid-navigation', action='store_true',
                        help='check default-speed native XTEST navigation in the layout popup')
    parser.add_argument('--live', action='store_true', help='exercise changing the active layout')
    remote_faults = parser.add_mutually_exclusive_group()
    remote_faults.add_argument('--missing-terminal', action='store_true',
                               help='freeze only the test exporter while it is retiring')
    remote_faults.add_argument('--restore-layout', action='store_true',
                               help='make the test layout installation helper fail to start')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.rapid_navigation and (args.remote_input or args.live):
        parser.error('--rapid-navigation runs in its own native session')
    if args.headless and (not args.live or not args.remote_input or args.restore_layout or args.missing_terminal):
        parser.error('--headless requires --live --remote-input without X11 fault injection')
    if (args.missing_terminal or args.restore_layout) and not (args.live and args.remote_input):
        parser.error('remote layout fault checks require --live --remote-input')
    base = Path(tempfile.mkdtemp(prefix='keyboard-settings-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, commands = base/'home', base/'profile', base/'locker-commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    record_path = profile/'config'/NAME
    source_paths = ['scripts/run-session.py', 'scripts/keyboard_profile.py', 'settings/main.py',
                    'settings/Keyboard.qml', 'settings/keyboard_settings.py', 'settings/Displays.qml',
                    'scripts/verify-keyboard-settings.py', 'scripts/verify-keyboard-layout.py',
                    'crates/luma-compositor/src/keyboard_layout.rs', 'crates/luma-compositor/src/remote_input.rs',
                    'scripts/remote_exporter.py', 'remote/gateway.py']
    result = dict(passed=False, remote=args.remote_input, live=args.live, checks=[], compositor_builds=[], launches={},
                  sources={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in source_paths})
    layout, variant = ('us', 'dvorak') if args.remote_input else ('de', '')
    requested = dict(version=1, layout=layout, variant=variant)
    reference = (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))
    reference_before = tuple(map(path_identity, reference))
    product, bundle, launch = ROOT, None, SESSION['launch']

    def check(name):
        result['checks'].append(name)
        print(name, flush=True)

    @contextmanager
    def desktop(name, *flags, selected_profile=profile):
        run = base/name
        if args.headless:
            flags = (*flags, '--headless')
        with launch(run, home, selected_profile, remote=args.remote_input,
                    extra_args=('--profile', 'release', *flags)) as (process, session):
            result['host_backend'] = session['host_backend']
            if args.headless:
                assert session['host_backend'] == 'headless' and session['display'] is None
                assert not (run/'backend-display.json').exists()
            result['launches'][name] = {key: session[key] for key in (
                'keyboard_layout', 'keyboard_variant', 'keyboard_layout_origin', 'keyboard_layout_invalid')}
            result['compositor_builds'].append(session['compositor_build']['sha256'])
            if bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = SESSION['Desktop'](run, session, control, remote)
                try:
                    yield desk
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert process.returncode == 0

    def state(desk):
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def view(desk):
        return state(desk).get('keyboard', {})

    def open_keyboard(desk, available=True):
        settings = desk.open_app('System Settings', APP_ID)
        wait(lambda: (w := desk.window(APP_ID)) and w['id'] == settings['id'] and w['active']
             and not w['layout_pending'] and w['id'] in desk.control.request('metrics')['presented_windows']
             and state(desk).get('finder', {}).get('field', {}).get('enabled'),
             'Settings is presented and ready for the search shortcut')
        desk.send('key', 'ctrl+f')
        wait(lambda: state(desk).get('finder', {}).get('field', {}).get('focused'), 'Settings finder focus')
        desk.send('type', '--clearmodifiers', '--', 'keyboard layout')
        wait(lambda: state(desk)['finder']['names'] == ['Keyboard layout'], 'keyboard layout search result')
        desk.send('key', 'Return')
        keyboard = wait(lambda: view(desk) if state(desk).get('section') == 'keyboard'
                        and view(desk).get('ready') and not view(desk).get('busy') else None, 'keyboard page ready')
        assert keyboard['available'] == available, keyboard
        return keyboard

    def click(desk, name):
        box = wait(lambda: box if (box := view(desk)[name])['enabled'] else None, name + ' enabled')
        desk.click(desk.window(APP_ID), box)

    def choose(desk, control, index, selection):
        click(desk, control)
        wait(lambda: view(desk)[control + '_popup'], control + ' menu opens')
        # Keep the pointer clear of the popup when navigation scrolls rows
        # under it. The delegates accept hover as well as keyboard selection.
        desk.send('mousemove', 8, 30)
        desk.send('key', 'Home')
        wait(lambda: view(desk)[control + '_highlight'] == 0, control + ' first entry')
        # Pace native XTEST taps through the popup transition. Keep RFB input
        # unchanged and require exactly one highlight change for every tap.
        down = ('Down',) if desk.remote else ('--delay', '50', 'Down')
        for position in range(1, index + 1):
            desk.send('key', *down)
            wait(lambda: view(desk)[control + '_highlight'] == position, control + f' entry {position}')
        desk.send('key', 'Return')
        return wait(lambda: current if (current := view(desk))['selection'] == list(selection) else None,
                    f'{control} selects {selection}')

    def exercise_navigation(desk):
        initial = open_keyboard(desk)['selection']
        result['navigation'] = []
        for count in (1, 3, 1, 5, 1):
            click(desk, 'layout')
            wait(lambda: view(desk)['layout_popup'], 'layout opens')
            desk.send('mousemove', 8, 30)
            desk.send('key', 'Home')
            wait(lambda: view(desk)['layout_highlight'] == 0, 'layout at start')
            for _ in range(count):
                desk.send('key', 'Down')
            try:
                wait(lambda: view(desk)['layout_highlight'] == count, f'layout advances {count} rows', 3)
            finally:
                current = view(desk)
                result['navigation'].append(dict(keys=count, highlighted=current['layout_highlight'],
                                                 popup=current['layout_popup'],
                                                 host=desk.control.request('metrics').get('native_host_keys')))
            desk.send('key', 'Escape')
            wait(lambda: not view(desk)['layout_popup'], 'layout dismissed')
            assert view(desk)['selection'] == initial
        check('rapid native navigation advances once per key and Escape preserves the selection')

    def exercise_live(desk, layouts):
        session, run = desk.session, desk.run

        def layout_state():
            layout = desk.state()['keyboard_layout']
            return {key: layout[key] for key in ('layout', 'variant', 'revision', 'live')}

        def app(pid):
            return next((row for row in desk.state()['windows'] if row['pid'] == pid
                         and row['mapped'] and row['visible'] and row['buffer']), None)

        def activate(window, entry=None):
            activate_window_menu(desk.control, run, window['id'], desk.send)
            if entry:
                x, y, width, height = entry
                desk.click(window, dict(x=x, y=y, width=width, height=height))

        def notes():
            return SESSION['read'](run/'qt-ime.json')

        def x11_text():
            return SESSION['read'](run/'x11-state.json').get('text')

        def request(layout, variant=''):
            return desk.control.request('set_keyboard_layout', layout=layout, variant=variant)

        notes_window = wait(lambda: app(session['demo_pid']), 'original Qt Notes')
        x11_window = wait(lambda: app(session['x11_pid']), 'original GTK XWayland editor')
        x11_entry = wait(lambda: SESSION['read'](run/'x11-geometry.json').get('entry'), 'original GTK editor geometry')
        actual_input = runpy.run_path(str(ROOT/'scripts/verify-remote-input.py'))['Input']
        with closing(actual_input(session['display'], session['xauthority'], lambda *a, **k: None)) as keyboard:
            def raw(*codes):
                for code in codes:
                    keyboard.raw_key(code, True)
                    keyboard.raw_key(code, False)

            initial = layout_state()
            assert initial == dict(layout='us', variant='dvorak', revision=0, live=True), initial
            activate(notes_window, (100, 180, 0, 0))
            wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'], 'initial Fcitx grab')
            raw(40)
            wait(lambda: notes().get('text') == 'e', 'Dvorak physical key reaches original Notes')
            activate(x11_window, x11_entry)
            raw(40)
            wait(lambda: x11_text() == 'e', 'Dvorak physical key reaches original GTK')
            check('both original client connections type Dvorak before any live change')

            settings = open_keyboard(desk)
            settings_window = desk.window(APP_ID)
            assert settings['active'] == 'English (Dvorak)' and settings['live']
            target = 1 + next(i for i, entry in enumerate(layouts) if entry['value'] == 'de')
            choose(desk, 'layout', target, ('de', ''))
            wait(lambda: not desk.state()['input_method_keyboard_grabbed'], 'Settings is outside text composition')
            keyboard.raw_key(50, True)
            try:
                wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
                     'left Shift is held')
                click(desk, 'apply_now')
                wait(lambda: 'Release held keys' in view(desk)['status'], 'busy change is explained in Settings')
                assert layout_state() == initial and not record_path.exists()
            finally:
                keyboard.raw_key(50, False)
            wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'left Shift release')
            check('Apply Now refuses to remap a key while it is held and offers a retry')
            invalid = request('us,de')
            missing = request('luma_no_such_layout')
            assert invalid['reason'] == 'invalid_keyboard_layout'
            assert missing['reason'] == 'keyboard_layout_unavailable'
            assert layout_state() == initial
            check('malformed and unavailable layout choices keep the active keymap')

            click(desk, 'apply_now')
            wait(lambda: 'Layout applied' in view(desk)['status'] and view(desk)['active'] == 'German',
                 'Settings confirms the running German layout')
            german = dict(layout='de', variant='', revision=1, live=True)
            assert layout_state() == german and not record_path.exists()
            assert desk.window(APP_ID)['id'] == settings_window['id'] and desk.window(APP_ID)['active']
            check('Settings applies German without replacing its window or writing the startup profile')
            capture(session['display'], session['xauthority'], base/'keyboard-settings.png', window=session['host_window'])

            activate(notes_window, (100, 180, 0, 0))
            wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'], 'Fcitx receives the new grab')
            raw(29, 52, 40)
            wait(lambda: notes().get('text') == 'ezyd', 'the same Qt editor uses German physical keys')
            activate(x11_window, x11_entry)
            raw(40, 29)
            wait(lambda: x11_text() == 'edz', 'the same XWayland editor uses the new keymap')
            assert app(session['demo_pid'])['id'] == notes_window['id'] and app(session['x11_pid'])['id'] == x11_window['id']
            check('existing Qt and GTK XWayland windows receive the new mapping without restarting')

            activate(notes_window, (100, 180, 0, 0))
            wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'], 'Fcitx returns to Notes')
            desk.send('key', 'ctrl+space')
            raw(57, 31, 43, 38, 32)
            wait(lambda: notes().get('preedit', '').replace(' ', '') == 'nihao', 'German physical keys compose Pinyin')
            assert request('us')['reason'] == 'keyboard_input_busy' and layout_state() == german
            assert notes().get('preedit', '').replace(' ', '') == 'nihao'
            raw(65)
            wait(lambda: '你好' in notes().get('text', '') and not notes().get('preedit'), 'original Pinyin commits')
            check('the new Fcitx grab composes Pinyin and an active composition blocks remapping')
            desk.send('key', 'ctrl+space')

            screen = runpy.run_path(str(ROOT/'scripts/verify-screen-keyboard.py'))
            pill, _ = wait(lambda: screen['panel'](desk, False), 'screen keyboard collapsed')
            desk.click(pill, dict(x=0, y=0, width=pill['width'], height=pill['height']))
            _, model = wait(lambda: screen['panel'](desk, True), 'screen keyboard opens after live switch')
            assert any(key['label'] == 'ä' for key in model['keys'])
            desk.send('keydown', 'Super_L')
            try:
                raw(40)
            finally:
                desk.send('keyup', 'Super_L')
            wait(lambda: desk.state()['workspaces']['desktop_shown'], 'German D activates Show Desktop')
            desk.send('keydown', 'Super_L')
            try:
                raw(40)
            finally:
                desk.send('keyup', 'Super_L')
            wait(lambda: not desk.state()['workspaces']['desktop_shown'], 'restore original desktop')
            check('the screen keyboard and letter shortcuts follow the live layout')

            activate(settings_window)
            choose(desk, 'layout', 0, ('', ''))
            click(desk, 'apply_now')
            wait(lambda: view(desk)['active'] == 'Session default' and 'Layout applied' in view(desk)['status'],
                 'Settings restores the session default')
            assert layout_state() == dict(layout='', variant='', revision=2, live=True)
            activate(x11_window, x11_entry)
            before = x11_text()
            raw(24)
            wait(lambda: len(x11_text()) == len(before)+1 and 'q' in x11_text(), 'default US physical Q')
            assert not record_path.exists()
            result['live_layouts'] = [initial, german, layout_state()]
            result['live_notes_text'] = notes()['text']
            result['live_x11_text'] = x11_text()
            check('Session default restores the original environment defaults without saving a profile value')

    def exercise_live_remote(desk, layouts):
        session, run, control = desk.session, desk.run, desk.control
        reference_core = session['compositor_pid']
        cookie, base_url = desk.remote.cookie, desk.remote.base

        def activate(pid, geometry=None):
            window = wait(lambda: next((row for row in desk.state()['windows'] if row['pid'] == pid
                                        and row['mapped'] and row['visible'] and row['buffer']), None),
                          'existing mapped window')
            activate_window_menu(control, run, window['id'], desk.send)
            if geometry:
                x, y, width, height = geometry
                desk.click(window, dict(x=x, y=y, width=width, height=height))
            return window['id']

        def notes():
            return SESSION['read'](run/'qt-ime.json')

        def x11():
            return SESSION['read'](run/'x11-state.json')

        def remote_state():
            return control.request('remote_input_status')['remote_input']

        def reconnect(revision):
            old, desk.remote = desk.remote, None
            previous = old.active
            try:
                next_session = wait(lambda: data if (data := SESSION['read'](run/'session.json')).get(
                    'remote_keyboard_layout', {}).get('revision') == revision and data.get('remote_status') == 'running'
                    else None, 'new gateway at the original address', 18)
                wait(lambda: old.socket.error, 'old WebSocket closed')
            finally:
                old.socket.close()
            assert next_session['compositor_pid'] == reference_core
            assert next_session['remote']['url'] == session['remote']['url']
            assert next_session['remote_input_source'] != previous['source_epoch']
            assert next_session['remote']['pid'] != desk.session['remote']['pid']
            replaced = next_session['remote']['exporter_pid'] != desk.session['remote']['exporter_pid']
            assert replaced != args.headless
            if args.headless:
                assert next_session['remote_exporter'] == dict(session['remote_exporter'],
                                                               source_epoch=next_session['remote_input_source'])
            desk.session = next_session
            fenced = remote_state()
            assert fenced['phase'] == 'fenced' and not fenced['changing_layout']
            assert fenced['terminal_count'] == previous['expected_terminal']
            assert fenced['source_epoch'] == next_session['remote_input_source']
            desk.remote = RemoteInput(next_session, run, control, cookie=cookie)
            assert desk.remote.base == base_url and desk.remote.active['owner_generation'] > previous['owner_generation']
            assert desk.remote.active['lease_generation'] > previous['lease_generation']
            assert old.http('/disconnect', {'lease': old.lease})[0] == 409
            assert remote_state()['browser_lease'] == desk.remote.lease
            result.setdefault('live_remote_transitions', []).append({
                'terminal_count': fenced['terminal_count'],
                'owner_generation': desk.remote.active['owner_generation'],
                'lease_generation': desk.remote.active['lease_generation'],
                'keyboard_layout': next_session['remote_keyboard_layout'],
                'exporter_replaced': replaced,
                'same_compositor_and_url': True,
            })

        qt_id = activate(session['demo_pid'], (100,180,0,0))
        wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'], 'Fcitx is ready')
        desk.send('key', 'z', 'y')
        wait(lambda: notes().get('text') == 'zy', 'old US Qt input')
        entry = wait(lambda: SESSION['read'](run/'x11-geometry.json').get('entry'), 'GTK editor geometry')
        gtk_id = activate(session['x11_pid'], entry)
        desk.send('key', 'z', 'y')
        wait(lambda: x11().get('text') == 'zy', 'old US GTK input')
        check('original Qt and GTK XWayland windows type through the initial authenticated RFB lease')

        settings = open_keyboard(desk)
        assert settings['live'] and not settings['apply_now']['enabled']
        window = desk.window(APP_ID)
        index = 1 + next(i for i, item in enumerate(layouts) if item['value'] == 'de')
        choose(desk, 'layout', index, ('de', ''))
        wait(lambda: not desk.state()['input_method_keyboard_grabbed'], 'Settings leaves text composition')
        desk.send('keydown', 'Shift_L')
        try:
            wait(lambda: control.request('metrics')['system_keys']['physical_keys'] == 1, 'remote Shift is held')
            click(desk, 'apply_now')
            wait(lambda: 'Release held keys' in view(desk)['status'], 'held key is explained')
            assert desk.state()['keyboard_layout']['revision'] == 0 and remote_state()['phase'] == 'active'
        finally:
            desk.send('keyup', 'Shift_L')
        wait(lambda: not control.request('metrics')['system_keys']['physical_keys'], 'remote Shift released')
        reply = control.request('set_keyboard_layout', layout='luma_invalid_layout', variant='')
        assert reply['reason'] == 'keyboard_layout_unavailable' and remote_state()['phase'] == 'active'
        check('a held key or an unavailable layout leaves the original remote lease connected')
        if args.restore_layout:
            blocked_log = run/'remote-keyboard-1-apply.log'
            blocked_log.mkdir(mode=0o700)
            try:
                click(desk, 'apply_now')
                reconnect(1)
                wait(lambda: view(desk)['active'] == 'Session default' and
                     'previous layout was restored' in view(desk)['status'], 'visible layout rollback')
                assert desk.state()['keyboard_layout']['reverted'] and not record_path.exists()
                assert activate(session['x11_pid'], entry) == gtk_id
                desk.send('key', 'q')
                wait(lambda: x11().get('text') == 'zyq', 'old layout still receives input')
                assert (run/'remote-keyboard-1-restore.log').read_text().strip().endswith('Remote key mapping verified')
                check('a failed installation restores the old layout and accepts input on the new lease')
            finally:
                blocked_log.rmdir()
            return
        click(desk, 'apply_now')
        reconnect(1)
        german = wait(lambda: data if (data := view(desk))['active'] == 'German'
                      and 'Layout applied' in data['status'] else None, 'Settings confirms the new layout')
        assert german['live'] and desk.window(APP_ID)['id'] == window['id']
        assert not record_path.exists()
        check('a new gateway and lease use the old browser origin and cookie after the verified terminal')
        if args.headless:
            strip = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
            frame = strip(desk.remote, 0, desk.remote.handshake['width'], desk.remote.handshake['height'])
            frame.save(base/'keyboard-settings.png')
        else:
            capture(session['display'], session['xauthority'], base/'keyboard-settings.png', window=session['host_window'])

        assert activate(session['demo_pid'], (100,180,0,0)) == qt_id
        wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'], 'new German grab')
        desk.send('key', 'z', 'y')
        wire = runpy.run_path(str(ROOT/'scripts/verify-remote-input-integration.py'))['key']
        desk.remote.send(wire(0xe4, True)+wire(0xe4, False), 'German adiaeresis')
        wait(lambda: notes().get('text') == 'zyzyä', 'new Qt German text')
        desk.send('key', 'ctrl+space', *'nihao')
        wait(lambda: notes().get('preedit','').replace(' ','') == 'nihao', 'fresh German Fcitx grab')
        assert control.request('set_keyboard_layout', layout='', variant='')['reason'] == 'keyboard_input_busy'
        desk.send('key', 'space')
        wait(lambda: notes().get('text') == 'zyzyä你好', 'committed Pinyin')
        desk.send('key', 'ctrl+space')
        assert activate(session['x11_pid'], entry) == gtk_id
        desk.remote.send(wire(0xfc,True)+wire(0xfc,False), 'German udiaeresis')
        wait(lambda: x11().get('text') == 'zyü', 'new GTK German text')
        check('the same Qt, Fcitx and XWayland clients use German after reconnection')

        assert activate(window['pid']) == window['id']
        choose(desk, 'layout', 0, ('', ''))
        click(desk, 'apply_now')
        reconnect(2)
        wait(lambda: view(desk)['active'] == 'Session default', 'original default restored')
        assert activate(session['x11_pid'], entry) == gtk_id
        desk.send('key', 'q')
        wait(lambda: x11().get('text') == 'zyüq', 'default US input after a second rotation')
        assert not record_path.exists()
        check('a second rotation restores default input without writing the profile or replacing application windows')

    def exercise_missing_terminal(desk, layouts):
        # The exporter and its authenticated lease belong to this test's private Xvfb.
        session = desk.session
        open_keyboard(desk)
        german = 1 + next(i for i, item in enumerate(layouts) if item['value'] == 'de')
        choose(desk, 'layout', german, ('de', ''))
        wait(lambda: not desk.state()['input_method_keyboard_grabbed'], 'Settings leaves text composition')
        before = desk.remote.active.copy()
        raw, desk.remote = desk.remote, None
        with closing(os.fdopen(os.pidfd_open(session['remote_exporter']['pid']), 'rb')) as process:
            try:
                signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
                reply = desk.control.request('set_keyboard_layout', layout='de', variant='')
                assert reply['status'] == 'accepted' and reply['keyboard_layout']['pending']
                check('layout request quarantines the only active lease before stopping the old producer')
                stopped = wait(lambda: state if (state := SESSION['read'](desk.run/'session.json')).get(
                    'remote_status') == 'source_blocked' else None, 'missing terminal blocks the source', 15)
                state = desk.control.request('remote_input_status')['remote_input']
                layout = desk.state()['keyboard_layout']
                assert state['phase'] == 'blocked' and state['terminal_count'] == before['terminal_count']
                assert state['source_epoch'] == before['source_epoch'] and not state['allows_input']
                assert layout['revision'] == 0 and not layout['pending'] and layout['layout'] == ''
                assert stopped['compositor_pid'] == session['compositor_pid']
                assert not (desk.run/'remote-exporter-2.log').exists() and not record_path.exists()
                result['blocked_layout'] = dict(reason=state['blocked_reason'], terminal_count=state['terminal_count'],
                                                keyboard_revision=layout['revision'])
                check('missing terminal leaves the original compositor and layout alive with input closed')
            finally:
                raw.socket.close()
                signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)

    try:
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        layouts = catalog()
        if args.rapid_navigation:
            with desktop('navigation', '--with-x11', '--with-ime', '--with-screen-keyboard',
                         '--keyboard-layout', 'us', '--keyboard-variant', 'dvorak') as desk:
                exercise_navigation(desk)
            assert tuple(map(path_identity, reference)) == reference_before
            result['passed'] = True
            return 0
        if args.live:
            flags = () if args.remote_input else ('--keyboard-layout', 'us', '--keyboard-variant', 'dvorak')
            with desktop('live', '--with-x11', '--with-ime', '--with-screen-keyboard', *flags) as desk:
                if args.missing_terminal:
                    exercise_missing_terminal(desk, layouts)
                else:
                    (exercise_live_remote if args.remote_input else exercise_live)(desk, layouts)
            assert tuple(map(path_identity, reference)) == reference_before
            check('the private session stops and leaves the reference display intact')
            result['passed'] = True
            return 0
        layout_index = 1 + next(i for i, entry in enumerate(layouts) if entry['value'] == layout)
        with desktop('first') as desk:
            keyboard = open_keyboard(desk)
            assert keyboard['active'] == 'Session default' and keyboard['selection'] == ['', '']
            assert not record_path.exists()
            check('Settings search opens the keyboard page without writing a choice')
            choose(desk, 'layout', layout_index, (layout, ''))
            if variant:
                variants = layouts[layout_index - 1]['variants']
                variant_index = 1 + next(i for i, entry in enumerate(variants) if entry['value'] == variant)
                choose(desk, 'variant', variant_index, (layout, variant))
            assert not record_path.exists()
            assert desk.session['keyboard_layout_origin'] == 'default'
            check('a draft leaves the running layout and profile untouched')

            record_path.mkdir(mode=0o700)
            click(desk, 'save')
            wait(lambda: 'Could not save' in view(desk)['status'], 'save failure in Settings')
            assert view(desk)['selection'] == [layout, variant] and record_path.is_dir()
            assert not list(record_path.parent.glob('.'+NAME+'.*'))
            record_path.rmdir()
            click(desk, 'save')
            saved = wait(lambda: current if 'Saved for' in (current := view(desk))['status'] else None, 'saved layout')
            assert json.loads(record_path.read_text()) == requested
            assert stat.S_IMODE(record_path.stat().st_mode) == 0o600
            assert saved['active'] == 'Session default' and saved['next'] != saved['active']
            check('a failed atomic save can be retried without changing the current layout')
            capture(desk.session['display'], desk.session['xauthority'], base/'keyboard-settings.png',
                    window=desk.session['host_window'])

        fixture = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))['build_fixture']
        locker, _ = fixture(base)
        runner = base/'locker'
        runner.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
        runner.chmod(0o700)
        with desktop('reopened', '--with-x11', '--session-locker', str(runner)) as desk:
            assert desk.session['keyboard_layout_origin'] == 'profile'
            assert (desk.session['keyboard_layout'], desk.session['keyboard_variant'] or '') == (layout, variant)
            exercise = runpy.run_path(str(ROOT/'scripts/verify-keyboard-layout.py'))['exercise']
            exercise(desk, desk.remote, layout, variant, commands, result)

        with desktop('override', '--keyboard-layout', 'us') as desk:
            assert desk.session['keyboard_layout_origin'] == 'argument' and desk.session['keyboard_layout'] == 'us'
            settings = open_keyboard(desk)
            assert settings['active'] == 'English (US)' and settings['origin'] == 'argument'
            assert settings['selection'] == [layout, variant] and json.loads(record_path.read_text()) == requested
            check('an explicit launch layout takes precedence while Settings keeps the saved selection')
            choose(desk, 'layout', 0, ('', ''))
            click(desk, 'save')
            wait(lambda: 'Saved for' in view(desk)['status'], 'reset to session default saved')
            assert json.loads(record_path.read_text()) == dict(version=1, layout='', variant='')
        with desktop('reset') as desk:
            assert desk.session['keyboard_layout_origin'] == 'default'
            assert desk.session['keyboard_layout'] is None and not desk.session['keyboard_layout_invalid']
            check('saving Session default restores the launcher defaults on the next session')

        if not args.remote_input:
            record_path.write_text(json.dumps(dict(version=1, layout='luma_invalid_layout', variant='')))
            contents = record_path.read_bytes()
            with desktop('invalid') as desk:
                assert desk.session['keyboard_layout_origin'] == 'default' and desk.session['keyboard_layout_invalid']
                settings = open_keyboard(desk)
                assert settings['invalid'] and 'unavailable' in settings['status']
                assert record_path.read_bytes() == contents
                check('an unavailable saved layout permits startup and shows a repair action')
                click(desk, 'save')
                wait(lambda: 'Saved for' in view(desk)['status'], 'saved replacement for invalid layout')
                assert json.loads(record_path.read_text()) == dict(version=1, layout='', variant='')
            with desktop('temporary', selected_profile=None) as desk:
                settings = open_keyboard(desk, available=False)
                assert not settings['save']['enabled'] and 'saved session profile' in settings['status']
                assert record_path.is_file()
                check('an ephemeral session explains how to save a layout and offers no save action')

        assert tuple(map(path_identity, reference)) == reference_before
        check('all private sessions stop and the reference display stays intact')
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
