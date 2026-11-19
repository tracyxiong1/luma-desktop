#!/usr/bin/env python3
"""Run declared desktop actions through the real Launcher and workspace state."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, record):
    send, run = desk.send, desk.run

    def shell():
        return HELPERS['read'](run/'shell-state.json')

    def state():
        return desk.state()['workspaces']

    def dock():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                     and w['visible']), None)

    def ready():
        view = shell()
        return (view.get('catalog_popup_visible') and view['switcher_ui'].get('catalog_popup_native_focused')
                and view['switcher_ui']['catalog_actions']['search_focused'])

    def query(text):
        if not ready():
            button = wait(lambda: shell()['switcher_ui']['buttons']['launcher'], 'actual Launcher entry')
            desk.click(wait(dock, 'actual dock root'), button)
            wait(ready, 'native Launcher focus')
        send('key', 'ctrl+a', 'BackSpace')
        send('type', '--clearmodifiers', '--', text)
        wait(lambda: shell().get('catalog_query') == text, 'literal search text')

    def matches(*keys):
        return [row.get('system_action') for row in shell()['filtered_catalog']] == list(keys)

    def action(query_text, key):
        query(query_text)
        wait(lambda: matches(key), 'original action result '+key)

    def apply(label, operation, expected, *, click=False, assist=None, feedback_suffix=''):
        previous = (shell().get('system_actions', {}).get('last') or {}).get('action_id')
        if assist:
            assist.press(label)
        elif click:
            box = wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'real selected action geometry')
            desk.click(wait(dock, 'Dock owning Launcher placement'), box)
        else:
            send('key', 'Return')

        def applied():
            diag = shell().get('system_actions', {})
            row = diag.get('last') or {}
            return row if (row.get('event') == 'reply' and row['action_id'] != previous
                           and row['action']['operation'] == operation and row['action_state'] == 'applied'
                           and row['consumed'] is True and diag['feedback'] == 'Completed: '+label+feedback_suffix
                           and expected(state())) else None

        result = wait(applied, 'applied desktop action '+label)
        wait(lambda: not shell()['catalog_popup_visible'], 'workspace scene change closes original Launcher')
        return result

    notes = wait(lambda: desk.window('org.luma.Probe'), 'original Notes')
    query('> switch desktop 99')
    wait(matches, 'nonexistent desktop does not resolve to a command')
    send('key', 'Return')
    assert state()['active'] == '1' and not shell()['system_actions']['last']
    record('an invalid workspace argument produces no executable result')

    action('> show desktop', 'system:desktop.show')
    apply('Show Desktop', 'show_desktop', lambda s: s['desktop_shown'])
    assert not desk.window('org.luma.Probe')
    query('> show desktop')
    wait(matches, 'previous search does not implicitly select its inverse')
    record('real search and Return apply Show Desktop through a consumed popup input pair')

    action('> undo', 'system:undo')
    apply('Undo Show Desktop', 'hide_desktop', lambda s: not s['desktop_shown'])
    wait(lambda: (w := desk.window('org.luma.Probe')) and w['id'] == notes['id'], 'original window returns')
    query('> undo')
    wait(matches, 'the inverse cannot be replayed as an undo')
    record('a confirmed inverse restores the original window and clears the one-shot undo')

    action('> switch to desktop 4', 'system:workspace.4')
    assert apply('Switch to Desktop 4', 'switch', lambda s: s['active'] == '4', click=True)['action']['workspace'] == '4'
    record('pointer activation switches only to the selected valid workspace')

    action('> undo', 'system:undo')
    apply('Undo Switch to Desktop 4', 'switch', lambda s: s['active'] == '1')
    record('switching back uses the original prior workspace identity')

    action('> show desktop', 'system:desktop.show')
    send('keydown', 'Return')
    try:
        wait(lambda: shell()['system_actions']['pending'] == 1, 'real held press is stored')
        query('> switch desktop 99')
        wait(lambda: shell()['system_actions']['pending'] == 0 and matches(), 'query edit revokes the original press')
    finally:
        send('keyup', 'Return')
    assert not state()['desktop_shown'] and state()['active'] == '1'
    record('changing the search while Return is held cannot apply the original desktop action')

    action('> show desktop', 'system:desktop.show')
    apply('Show Desktop', 'show_desktop', lambda s: s['desktop_shown'])
    send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
    wait(lambda: not state()['desktop_shown'], 'normal shortcut supersedes the applied action')
    query('> undo')
    wait(matches, 'an intervening workspace revision removes the old inverse')
    record('an intervening workspace change expires the original undo')

    action('> show desktop', 'system:desktop.show')
    apply('Show Desktop', 'show_desktop', lambda s: s['desktop_shown'])
    action('> switch to desktop 4', 'system:workspace.4')
    apply('Switch to Desktop 4', 'switch', lambda s: s['active'] == '4' and not s['desktop_shown'],
          feedback_suffix=' · Undo unavailable for this switch from Show Desktop.')
    query('> undo')
    wait(matches, 'a two-effect switch does not publish a partial inverse')
    action('> switch to desktop 1', 'system:workspace.1')
    apply('Switch to Desktop 1', 'switch', lambda s: s['active'] == '1')
    record('switching from Show Desktop explains why the complete inverse is unavailable')

    query('>')
    wait(lambda: matches('system:desktop.show', 'system:workspace.4', 'system:undo'), 'action list renders')
    time.sleep(.2)  # Allow the final painted frame to follow the model diagnostic.
    session = desk.session
    capture(session['display'], session['xauthority'], run/'system-actions.png', session['host_window'])
    query('Luma Notes')
    wait(lambda: matches(None) and shell()['filtered_catalog'][0]['desktop_id']=='org.luma.Notes.desktop',
         'ordinary app search is intact')
    record('ordinary search results remain application entries')

    if not desk.remote:
        Access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        actor = Access(desk.session, run)
        try:
            wait(lambda: actor.request('locate'), 'actual AT-SPI Shell registration')
            action('> show desktop', 'system:desktop.show')
            row = apply('Show Desktop', 'show_desktop', lambda s: s['desktop_shown'], assist=actor)
            assert row['actor'] == 'native_accessibility'
            action('> restore windows', 'system:desktop.restore')
            apply('Restore Windows', 'hide_desktop', lambda s: not s['desktop_shown'])
            record('AT-SPI activates the real system action and Restore Windows remains searchable')
        finally:
            actor.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'system-actions-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = base/'home', base/'session', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    storage = SessionProfile(profile)
    (profile/'state/workspaces.json').write_text(json.dumps({'version':1, 'ids':[1,4], 'active':1, 'next':5}))
    storage.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    paths = [Path(__file__).resolve(), ROOT/'crates/luma-compositor/src/shell_actions.rs',
             *[ROOT/'shell'/name for name in ('main.py', 'Shell.qml', 'launch_owners.py', 'switcher_actions.py',
                                             'workspace_actions.py', 'system_actions.py')]]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON':'1', 'GSETTINGS_BACKEND':'memory'}
        with HELPERS['launch'](run, home, profile, remote=args.remote_input, extra_env=environment) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), record)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the isolated session shuts down with its reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
