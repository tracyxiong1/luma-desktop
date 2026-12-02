#!/usr/bin/env python3
"""Save a keyboard layout through Settings and reopen the same private profile."""
import argparse
from contextlib import contextmanager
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
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.Settings'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='keyboard-settings-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, commands = base/'home', base/'profile', base/'locker-commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    record_path = profile/'config'/NAME
    source_paths = ['scripts/run-session.py', 'scripts/keyboard_profile.py', 'settings/main.py',
                    'settings/Keyboard.qml', 'settings/keyboard_settings.py', 'settings/Displays.qml',
                    'scripts/verify-keyboard-settings.py', 'scripts/verify-keyboard-layout.py']
    result = dict(passed=False, remote=args.remote_input, checks=[], compositor_builds=[], launches={},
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

    try:
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        layouts = catalog()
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
    (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
