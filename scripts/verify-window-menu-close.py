#!/usr/bin/env python3
"""Verify graceful window close from actual Dock and menu-bar input."""
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
HELPERS, NOTES = RECOVERY['helpers'], RECOVERY['notes']
ROOTS, FOCUS_NOTES = RECOVERY['roots'], RECOVERY['focused']


def exercise(desk, record, desktop_contexts):
    def shell():
        return HELPERS.read(desk.run/'shell-state.json')

    def panel():
        return shell().get('top_panel', {})

    def top_menu():
        return panel().get('menu', {})

    def find_window(identity):
        return next((window for window in desk.state()['windows'] if window['id'] == identity
                     and window['mapped']), None)

    def top_window(window_id):
        desk.send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'the actual menu bar is focused')
        desk.send('key', 'Right')
        wait(lambda: panel().get('window_focused'), 'the original Window title is focused')
        desk.send('key', 'space')
        return wait(lambda: menu if (menu := top_menu()).get('visible') and menu.get('native_focused')
                    and menu.get('window') == str(window_id) and menu.get('actions') else None,
                    'the Window page binds to the original window')

    def focus_top_close(window_id):
        opened = top_window(window_id)
        for _ in opened['actions']:
            current = top_menu()
            assert current['opening'] == opened['opening']
            if current['focused_action'] == 'Close Window':
                wait(lambda: any(row['name'] == 'Close Window' and row['visible'] and row['enabled']
                                 for row in top_menu()['actions']), 'the selected Close Window button scrolls into view')
                return opened
            desk.send('key', 'Tab')
            wait(lambda: top_menu()['focused_action'] != current['focused_action'], 'the actual Window menu advances')
        raise AssertionError('Close Window is not keyboard reachable')

    def close_from_top(window_id):
        opened = focus_top_close(window_id)
        previous = (shell()['window_actions']['last'] or {}).get('action_id')
        desk.send('key', 'Return')

        def submitted():
            reply = shell()['window_actions']['last'] or {}
            parts = opened['opening'].split(':')
            if (reply.get('action_id') != previous and reply.get('window') == str(window_id)
                    and reply.get('popup') == parts[0] and reply.get('opening') == parts[-1]
                    and reply.get('operation') == 'close' and reply.get('action_state') == 'submitted'
                    and reply.get('consumed') and not top_menu().get('visible')):
                return reply

        return wait(submitted, 'the original menu submits an application close for the selected window')

    first = desk.open_app('Luma Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
    FOCUS_NOTES(desk, first, 1)
    desk.send('type', '--clearmodifiers', '--', 'First unsaved note')
    NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
    NOTES.click_button(desk, first, 'newNoteWindow')
    second = wait(lambda: next((window for window in ROOTS(desk.control) if window['id'] != first['id']), None),
                  'the same Notes process opens a second window')
    assert first['pid'] == second['pid']
    FOCUS_NOTES(desk, second, 2)
    desk.send('type', '--clearmodifiers', '--', 'Second unsaved note')
    NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
    FOCUS_NOTES(desk, first, 1)

    def discard_visible():
        return NOTES.diagnostic(desk.run, first)[1].get('chrome', {}).get('discardNote')

    focus_top_close(first['id'])
    previous = shell()['window_actions']['last']
    desk.send('keydown', 'Return')
    wait(lambda: shell()['window_actions']['pending'] == 1, 'the original Close Window button holds its real press')
    desk.send('key', 'Escape')
    wait(lambda: not top_menu().get('visible') and shell()['window_actions']['pending'] == 0,
         'Escape dismisses the menu and cancels its held Close Window gesture')
    desk.send('keyup', 'Return')
    if panel().get('native_focused'):
        desk.send('key', 'Escape')
    wait(lambda: find_window(first['id'])['active'], 'the original Notes retains actual focus')
    assert shell()['window_actions']['last'] == previous and not discard_visible()
    NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
    record('Escape cancels a held Close Window confirmation and the original draft remains editable')

    assert find_window(first['id'])['can_close']
    reply = activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='close',
                                 pointer=not desk.remote)['window_action']
    assert reply['action_state'] == 'submitted'

    wait(discard_visible, 'the original Notes receives its real unsaved document prompt')
    assert find_window(first['id']) and find_window(second['id'])
    wait(lambda: find_window(first['id'])['active'] and not desk.state()['dock_keyboard']['active'],
         'keyboard focus leaves the Dock for the requesting window')
    desk.send('key', 'Escape')
    wait(lambda: not discard_visible(), 'cancel dismisses the application prompt')
    NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
    NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
    record('the Dock requests close for the selected Notes window and cancel keeps both drafts', reply=reply)

    if desktop_contexts:
        create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
        create_workspace(desk)
        desk.send('key', 'Super_L+Left')
        wait(lambda: desk.state()['workspaces']['active'] == '1', 'return to the original Notes desktop')
        FOCUS_NOTES(desk, second, 2)
        desk.send('key', 'Super_L+Shift_L+Right')
        wait(lambda: find_window(second['id'])['workspace'] == '2', 'move only the other Notes window')
        desk.send('key', 'Super_L+Right')
        wait(lambda: find_window(second['id'])['active'] and desk.state()['workspaces']['active'] == '2',
             'the other draft has focus on Desktop 2')
        assert find_window(first['id'])['workspace'] == '1' and not find_window(first['id'])['visible']
        for source in ('another desktop', 'Show Desktop'):
            if source == 'Show Desktop':
                desk.send('key', 'Super_L+d')
                wait(lambda: desk.state()['workspaces']['desktop_shown'] and not find_window(first['id'])['visible'],
                     'Show Desktop hides the original draft')
            before = desk.state()['workspaces']
            reply = activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='close',
                                         pointer=not desk.remote)['window_action']
            assert reply['action_state'] == 'submitted'
            wait(discard_visible, f'Notes receives its real unsaved document prompt from {source}')
            wait(lambda: desk.state()['workspaces']['active'] == '1'
                 and not desk.state()['workspaces']['desktop_shown']
                 and find_window(first['id'])['active'] and find_window(first['id'])['visible']
                 and first['id'] in desk.control.request('metrics')['presented_windows']
                 and not desk.state()['dock_keyboard']['active'], f'the prompt is visible and receives focus from {source}')
            desk.send('key', 'Escape')
            wait(lambda: not discard_visible(), f'Escape reaches the original draft after closing from {source}')
            NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
            NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
            assert find_window(first['id'])['workspace'] == '1' and find_window(second['id'])['workspace'] == '2'
            record(f'Close Window from {source} reveals the selected draft and allows cancellation', reply=reply,
                   from_workspace=before['active'], desktop_was_shown=before['desktop_shown'],
                   target_workspace=find_window(first['id'])['workspace'], other_window=second['id'])

    FOCUS_NOTES(desk, first, 1)
    reply = close_from_top(first['id'])
    wait(discard_visible, 'the Window menu also reaches the original application prompt')
    NOTES.click_button(desk, first, 'discardNote')
    wait(lambda: not find_window(first['id']), 'confirming discard closes only the requested window')
    assert find_window(second['id'])['pid'] == second['pid']
    NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
    record('the Window menu closes only the originally selected window after its own confirmation', reply=reply)

    x11 = wait(lambda: next((window for window in desk.state()['windows'] if window['title'] == 'Luma X11 Probe'
                            and window['mapped'] and window['can_close']), None),
               'an actual XWayland GTK window advertises graceful close')
    x11_env = dict(os.environ, DISPLAY=desk.session['xwayland_display'], XAUTHORITY=desk.session['xwayland_authority'])

    def property_command(*args):
        return subprocess.check_output(['xprop', '-id', str(x11['x11_id']), *args], env=x11_env, text=True, timeout=5)

    assert 'WM_DELETE_WINDOW' in property_command('WM_PROTOCOLS')
    property_command('-remove', 'WM_PROTOCOLS')
    wait(lambda: not find_window(x11['id'])['can_close'], 'the live X11 protocol change disables Close Window')
    activate_window_menu(desk.control, desk.run, x11['id'], desk.send)
    disabled = top_window(x11['id'])
    assert any(row['name'] == 'Close Window' and not row['enabled'] for row in disabled['actions'])
    desk.send('key', 'Escape')
    wait(lambda: not top_menu().get('visible') and panel().get('native_focused'), 'the menu returns to the title bar')
    desk.send('key', 'Escape')
    wait(lambda: find_window(x11['id'])['active'], 'the legacy X11 window remains open and receives focus')
    record('an XWayland window without a close protocol remains open and its menu disables Close Window')

    property_command('-f', 'WM_PROTOCOLS', '32a', '-set', 'WM_PROTOCOLS', 'WM_DELETE_WINDOW')
    assert 'WM_DELETE_WINDOW' in property_command('WM_PROTOCOLS')
    wait(lambda: find_window(x11['id'])['can_close'], 'the original X11 window restores graceful close support')
    reply = close_from_top(x11['id'])
    wait(lambda: not find_window(x11['id']), 'the GTK client handles its actual WM_DELETE_WINDOW message')
    assert find_window(second['id'])['pid'] == second['pid']
    FOCUS_NOTES(desk, second, 2)
    desk.send('key', 'End', 'type', '--clearmodifiers', '--', '.')
    NOTES.note_state(desk.run, second, 'Second unsaved note.', dirty=True, slot=2)
    record('an advertised WM_DELETE_WINDOW closes only the selected XWayland app and leaves Notes editable', reply=reply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--desktop-contexts', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='window-menu-close-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, remote=args.remote_input, desktop_contexts=args.desktop_contexts, checks=[])

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, HELPERS.launch
        if args.installed_bundle:
            product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
            result['installed_bundle'] = {name: bundle[name] for name in ('name', 'commit', 'profile')}
        profile_name = bundle['profile'] if bundle else 'release'
        with tempfile.TemporaryDirectory(prefix='luma-menu-close-') as temp:
            home, profile = (Path(temp)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            run = base/'session'
            with launch(run, home, profile, remote=args.remote_input, demo=False,
                        extra_args=('--profile', profile_name, '--with-x11'),
                        extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['compositor'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                        product/'target'/profile_name/'luma-compositor')
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), record, args.desktop_contexts)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
