#!/usr/bin/env python3
"""Save a keyboard layout through Settings and reopen the same private profile."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import runpy
import shlex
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
    parser.add_argument('--live', action='store_true', help='exercise changing the active native layout')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.live and args.remote_input:
        parser.error('--live uses the native session')
    base = Path(tempfile.mkdtemp(prefix='keyboard-settings-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, commands = base/'home', base/'profile', base/'locker-commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    record_path = profile/'config'/NAME
    source_paths = ['scripts/run-session.py', 'scripts/keyboard_profile.py', 'settings/main.py',
                    'settings/Keyboard.qml', 'settings/keyboard_settings.py', 'settings/Displays.qml',
                    'scripts/verify-keyboard-settings.py', 'scripts/verify-keyboard-layout.py',
                    'crates/luma-compositor/src/keyboard_layout.rs']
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
        with launch(run, home, selected_profile, remote=args.remote_input,
                    extra_args=('--profile', 'release', *flags)) as (process, session):
            result['launches'][name] = {key: session[key] for key in (
                'keyboard_layout', 'keyboard_variant', 'keyboard_layout_origin', 'keyboard_layout_invalid')}
            result['compositor_builds'].append(session['compositor_build']['sha256'])
            if bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    yield SESSION['Desktop'](run, session, control, remote)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0

    def state(desk):
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def view(desk):
        return state(desk).get('keyboard', {})

    def open_keyboard(desk, available=True):
        desk.open_app('System Settings', APP_ID)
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
        for position in range(1, index + 1):
            desk.send('key', 'Down')
            wait(lambda: view(desk)[control + '_highlight'] == position, control + f' entry {position}')
        desk.send('key', 'Return')
        return wait(lambda: current if (current := view(desk))['selection'] == list(selection) else None,
                    f'{control} selects {selection}')

    def exercise_live(desk, layouts):
        session, run = desk.session, desk.run

        def layout_state():
            return desk.state()['keyboard_layout']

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

    try:
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        layouts = catalog()
        if args.live:
            with desktop('live', '--with-x11', '--with-ime', '--with-screen-keyboard',
                         '--keyboard-layout', 'us', '--keyboard-variant', 'dvorak') as desk:
                exercise_live(desk, layouts)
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
            if args.remote_input:
                assert not keyboard['live'] and not keyboard['apply_now']['enabled']
                reply = desk.control.request('set_keyboard_layout', layout='de', variant='')
                assert reply['reason'] == 'remote_keyboard_layout_requires_restart'
                check('a remote session exposes the startup choice and refuses a live seat-only change')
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
