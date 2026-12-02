#!/usr/bin/env python3
"""Check a held Switch button when an application changes representative windows."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_launch import build_fixture, launch_fifo_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def selected_preview(state):
    preview = state.get('switcher', {})
    if preview.get('active'):
        entry = next(e for e in preview['entries'] if e['id'] == preview['selected'])
        return dict(generation=preview['generation'], entry=entry['id'], window=entry['window'],
                    selection_revision=preview.get('selection_revision'))


def exercise(desk, probe, diagnostic, result):
    read = SESSION['read']
    sequence = 0

    def client():
        assert probe.poll() is None, probe.returncode
        return read(diagnostic)

    def command(text):
        nonlocal sequence
        sequence += 1
        probe.stdin.write((text+'\n').encode())
        probe.stdin.flush()
        wait(lambda: client().get('sequence') == sequence, 'the client completes '+text)

    def window(index):
        return next((w for w in desk.state()['windows']
                     if w['pid'] == probe.pid and w['mapped'] and w['buffer']
                     and w['title'] == f'Luma Protocol {index}'), None)

    def shell():
        return read(desk.run/'shell-state.json')

    def button(name):
        def ready():
            state, snapshot = desk.state(), shell()
            ui = snapshot.get('switcher_ui', {})
            if any(ui.get(k) != state['switcher'][k] for k in ('active', 'generation', 'selected')):
                return None
            box = ui.get('buttons', {}).get(name)
            if box and box['visible'] and box['enabled']:
                dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock' and w['mapped'])
                return dock, box, state['outputs'][0]['scale']
        return wait(ready, 'visible and enabled '+name)

    def click(name):
        dock, box, _ = button(name)
        desk.click(dock, box)

    first = wait(lambda: window(0), 'first client window is mapped')
    command('create 1 -1 0')
    second = wait(lambda: window(1), 'second client window is mapped')
    application = probe.wait_for_claims(desk.control)['id']
    assert window(0)['application'] == window(1)['application'] == application
    activate_window_menu(desk.control, desk.run, first['id'], desk.send)
    wait(lambda: client()['keyboard'] == 0, 'first client window receives focus')
    notes = wait(lambda: desk.window('org.luma.Probe'), 'demo Notes is mapped')
    activate_window_menu(desk.control, desk.run, notes['id'], desk.send)
    wait(lambda: desk.window('org.luma.Probe')['active'], 'Notes receives focus')
    click('apps')
    original = wait(lambda: selected_preview(desk.state()), 'application preview opens')
    if original['entry'] != application:
        click('next')
        original = wait(lambda: (preview := selected_preview(desk.state())) and preview['entry'] == application
                        and preview, 'select the two-window application')
    assert original['window'] == first['id'], original

    def observe(target):
        def ready():
            core = selected_preview(desk.state())
            view = selected_preview(shell().get('state', {}))
            if core == view and core and core['window'] == target:
                return core
        observed = wait(ready, 'Core and Shell show the expected representative')
        assert (observed['generation'], observed['entry']) == (original['generation'], original['entry'])
        result.setdefault('representatives', []).append(observed)
        return observed

    observe(first['id'])
    dock, box, scale = button('confirm')
    offset = dock['geometry_offset']
    x = dock['x']-offset['x']+box['x']+box['width']/2
    y = dock['y']-offset['y']+box['y']+box['height']/2
    desk.send('mousemove', round(x*scale), round(y*scale), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'the real button is held')
    command('hide 0')
    fallback = observe(second['id'])
    wait(lambda: shell()['dock_actions']['pending'] == 1, 'Shell still holds the original press')
    command('show 0 -1 0')
    assert wait(lambda: window(0), 'original role remaps')['id'] == first['id']
    assert observe(second['id']) == fallback
    command('hide 1')
    returned = observe(first['id'])
    if original['selection_revision'] is not None:
        assert original['selection_revision'] < fallback['selection_revision'] < returned['selection_revision']
    new_dock, new_box, new_scale = button('confirm')
    assert (new_dock['x'], new_dock['y'], new_dock['geometry_offset'], new_box, new_scale) == (
        dock['x'], dock['y'], offset, box, scale)

    previous = shell()['dock_actions']['last']
    desk.send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'the original release drains')

    def outcome():
        actions = shell()['dock_actions']
        return actions['last'] if actions['last'] != previous and actions['pending'] == 0 else None

    reply = wait(outcome, 'Shell handles the original release')
    result['old_release'] = dict(reply=reply, preview=selected_preview(desk.state()),
                                 focused=[w['id'] for w in desk.state()['windows'] if w['active']])
    assert reply == dict(event='local_rejection', reason='switcher_selection_changed', sent=False), result['old_release']
    assert result['old_release']['preview'] == returned and result['old_release']['focused'] == [notes['id']]
    result['checks'].append('old release leaves Notes and application preview unchanged')

    before = [w['keys'] for w in client()['windows'][:2]]
    click('confirm')
    wait(lambda: not desk.state()['switcher']['active'] and window(0)['active'] and client()['keyboard'] == 0,
         'fresh Switch click activates the original client')
    desk.send('key', 'y')
    wait(lambda: [w['keys'] for w in client()['windows'][:2]] == [before[0]+1, before[1]],
         'only the freshly selected client window receives the key')
    result['checks'].append('fresh click switches and the intended window receives the next key')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', required=True, nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    root = Path(tempfile.mkdtemp(prefix='switcher-withdrawal-', dir=ROOT/'.local/verification'))
    print(root, flush=True)
    home, run = root/'home', root/'session'
    home.mkdir(mode=0o700)
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  bundle={k: manifest[k] for k in ('name', 'commit', 'profile')},
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    try:
        binary, _ = build_fixture(root/'client-build')
        profile = root/'profile'
        with launch(run, home, profile, remote=args.remote_input,
                    extra_args=('--profile', manifest['profile'])) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert executable == product/'target'/manifest['profile']/'luma-compositor'
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                diagnostic = run/'switcher-probe.json'
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    probe = launch_fifo_fixture(control, session, run, desk.send,
                        desktop_id='org.luma.SwitcherProbe.desktop', name='Switcher Probe',
                        argv=[binary], app_ids=['org.luma.ModalProtocol'],
                        environment={'LUMA_MODAL_PROTOCOL_LOG': diagnostic}, data_home=profile/'data')
                    try:
                        exercise(desk, probe, diagnostic, result)
                    finally:
                        try:
                            probe.terminate()
                            probe.wait(timeout=5)
                        finally:
                            probe.close()
                finally:
                    if remote:
                        remote.close(control)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        result['reference_display_unchanged'] = [path_identity(path) for path in references] == reference_before
        result['passed'] &= result['reference_display_unchanged']
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    assert result['passed'], result


if __name__ == '__main__':
    main()
