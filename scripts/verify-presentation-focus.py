#!/usr/bin/env python3
"""Check fullscreen focus and role classification without toolkit activation requests."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from control_client import ControlClient
from validation import DesktopTarget, source_digests, verification_root, wait
from validation_dock import activate_window_menu
from validation_launch import build_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    if not __debug__:
        parser.error('Assertions required')
    helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    product = DesktopTarget(helpers, args.installed_bundle)
    root = verification_root(ROOT)
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='presentation-focus-', dir=root))
    print(base, flush=True)
    def sources():
        return source_digests(ROOT, product.root,
            drivers=['scripts/verify-presentation-focus.py', 'scripts/verify-session-profile.py',
                     'scripts/validation.py', 'scripts/validation_dock.py', 'scripts/validation_launch.py',
                     'scripts/validation_remote.py', 'scripts/control_client.py', 'tests/clients/modal_protocol.c'],
            runtime=['crates/luma-compositor/src/'+name for name in
                     ('control.rs', 'window_layout.rs', 'focus.rs', 'state.rs')])

    result = dict(passed=False, checks=[], source_sha256=sources(), remote_input=args.remote_input)
    try:
        exercise(base, helpers, product, result)
        assert sources() == result['source_sha256']
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        try:
            product.check_seal(result)
        except Exception:
            result['passed'] = False
            raise
        finally:
            (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


def exercise(base, helpers, product, result):
    home, run = base/'home', base/'session'
    home.mkdir()
    remote = result['remote_input']
    # Use the real wallpaper prefix and Shell app ID in a different process.
    # Neither of these client-controlled fields may make a window a panel.
    titles = {'foreign': 'Luma Desktop Background: Foreign', 'editor': 'editor'}
    with tempfile.TemporaryDirectory(dir=base) as build, ExitStack() as stack:
        binary, result['protocols'] = build_fixture(Path(build))
        extra = () if product.manifest else ('--profile', 'release')
        process, session = stack.enter_context(product.launch(
            run, home, base/'profile', demo=False, remote=remote, extra_args=extra))
        result['compositor_sha256'] = session['compositor_build']['sha256']
        control = stack.enter_context(ControlClient(session['runtime']))
        viewer = RemoteInput(session, run, control) if remote else None
        if viewer:
            stack.callback(viewer.close, control)
        desk = helpers['Desktop'](run, session, control, viewer)
        output = desk.state()['outputs'][0]['name']

        def window(title):
            return next((w for w in desk.state()['windows'] if w['mapped'] and w['buffer']
                         and w['title'] == title), None)

        clients = {}
        for role, prefix in titles.items():
            env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=session['runtime'],
                       WAYLAND_DISPLAY=session['wayland_display'], LUMA_MODAL_PROTOCOL_TITLE=prefix,
                       LUMA_MODAL_PROTOCOL_FIT_CONFIGURES='1', LUMA_MODAL_PROTOCOL_LOG=str(base/f'{role}.json'))
            if role == 'foreign':
                env['LUMA_MODAL_PROTOCOL_APP_ID'] = 'org.luma.Shell'
            client = stack.enter_context(subprocess.Popen(
                [binary], env=env, stdin=subprocess.PIPE, text=True))
            stack.callback(client.terminate)
            clients[role] = client
            row = wait(lambda: window(prefix+' 0'), role)
            assert row['pid'] == client.pid and row['role'] == 'application' and row['shell_panel'] is None
            if role == 'foreign':
                assert row['app_id'] == 'org.luma.Shell'
                shell = wait(lambda: next((w for w in desk.state()['windows']
                                          if w['shell_panel'] == 'wallpaper' and w['mapped']), None),
                             'the authenticated Shell owns a distinct wallpaper')
                assert shell['pid'] != row['pid'] and shell['role'] == 'background'
                result['checks'].append('a matching title prefix and app ID do not identify the Shell')

        wait(lambda: window('editor 0')['visible'], 'editor visible')
        editor = window('editor 0')
        if not editor['active']:
            activate_window_menu(control, run, editor['id'], desk.send)
        wait(lambda: window('editor 0')['active'], 'editor focus')
        for key, role, index, delay in [('F4', 'editor', 1, 0), ('F5', 'foreign', 1, 0),
                                        ('F5', 'editor', 2, 1.2), ('F5', 'editor', 3, 0)]:
            before = json.loads((base/'editor.json').read_text())['windows'][0]['key_releases']
            desk.send('key', key)
            wait(lambda: json.loads((base/'editor.json').read_text())['windows'][0]['key_releases'] > before,
                 'editor received key release')
            time.sleep(delay)
            target = f'{titles[role]} {index}'
            print(f'create_fullscreen {index} {output}', file=clients[role].stdin, flush=True)
            seen = wait(lambda: window(target), target)
            assert seen['fullscreen'] and (seen['pid'] != editor['pid']) == (role == 'foreign')
            assert seen['role'] == 'application' and seen['shell_panel'] is None
            time.sleep(.35)
            expected = 'editor 3' if index == 3 else 'editor 0'
            active = [w['title'] for w in desk.state()['windows'] if w['active']]
            assert active == [expected], (target, active)
            # The protocol log catches even a momentary focus transfer.
            state = json.loads((base/f'{role}.json').read_text())
            enters = state['windows'][index]['keyboard_enters']
            assert enters == int(index == 3), (target, enters)
            result['checks'].append(dict(key=key, target=target, delay=delay, active=active, enters=enters))
    assert process.returncode == 0


if __name__ == '__main__':
    main()
