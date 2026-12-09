#!/usr/bin/env python3
"""Run declared desktop actions through the real Launcher and workspace state."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import socket
import subprocess
import sys
import time

from capture import capture
from control_client import ControlClient
from portal_runtime import verify
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, record, preference, *, short_output=None, short_height=280):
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
            if shell().get('catalog_popup_visible'):
                target = wait(lambda: box if (box := shell()['switcher_ui']['catalog_actions'].get('search'))
                              and box.get('visible') else None, 'visible Launcher search field')
            else:
                target = wait(lambda: shell()['switcher_ui']['buttons']['launcher'], 'actual Launcher entry')
            desk.click(wait(dock, 'actual dock root'), target)
            wait(ready, 'native Launcher focus')
        send('key', 'ctrl+a', 'BackSpace')
        send('type', '--clearmodifiers', '--', text)
        wait(lambda: shell().get('catalog_query') == text, 'literal search text')

    def matches(*keys):
        return [row.get('system_action') for row in shell()['filtered_catalog']] == list(keys)

    def action(query_text, key):
        query(query_text)
        wait(lambda: matches(key), 'original action result '+key)

    def apply(label, operation, expected, *, click=False, point=None, assist=None, feedback_suffix=''):
        previous = (shell().get('system_actions', {}).get('last') or {}).get('action_id')
        if assist:
            assist.press(label, 'list item')
        elif point is not None:
            send('mousemove', *point, 'click', 1)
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
    if short_output is not None:
        narrow = (640, 480) if desk.remote else (320, short_height)
        short_output['output'] = list(narrow)

        def resize(width, height):
            if desk.remote:
                desk.remote.configure_output(width, height, 1)
            else:
                send('windowsize', '--sync', desk.session['host_window'], width, height)

            def presented():
                output, = desk.state()['outputs']
                return ((output['width'], output['height']) == (width, height)
                        and output['configuration_id'] == output['presented_configuration_id']
                        and shell().get('top_panel', {}).get('width') == width)

            wait(presented, 'the new standalone output size is presented')

        def visible_action(opening, key, step):
            def focused():
                view = shell()
                ui = view['switcher_ui']
                row = ui['catalog_actions']
                if (row['opening'] != opening or row['result_desktop_id'] != key
                        or not row.get('result_focused') or not ui['catalog_popup_native_focused']):
                    return None
                popup = desk.control.request('metrics')['shell_popup_geometry']
                tray = dock()
                output = view['state']['outputs'][0]
                if (not popup or not tray or popup['height'] != min(484, tray['y'] - 36)
                        or not 0 <= popup['x'] < popup['x'] + popup['width'] <= output['width']
                        or not 28 <= popup['y'] < popup['y'] + popup['height'] <= tray['y']):
                    return None
                box = row['result_popup_geometry']
                short_output[step] = dict(popup=popup, row=row)
                if (row['result_in_view'] and box and box['enabled'] and not row['result_title']['truncated']
                        and 0 <= box['x'] < box['x'] + box['width'] <= popup['width']
                        and 0 <= box['y'] < box['y'] + box['height'] <= popup['height']):
                    return (round(popup['x'] + box['x'] + box['width']/2),
                            round(popup['y'] + box['y'] + box['height']/2))

            return wait(focused, f'the focused desktop action fully fits after {step}')

        def visible_feedback(opening, key, step, text):
            visible_action(opening, key, step)
            after = short_output[step]
            status = after['row']['status_popup_geometry']
            selected = after['row']['result_popup_geometry']
            assert status['visible']
            assert 0 <= status['x'] < status['x'] + status['width'] <= after['popup']['width']
            assert selected['y'] + selected['height'] <= status['y'] < status['y'] + status['height'] <= after['popup']['height']
            assert shell()['system_actions']['feedback'] == text
            after['feedback'] = text
            return status

        resize(1280, 800)
        action('> switch desktop 4', 'system:workspace.4')
        opening = shell()['switcher_ui']['catalog_actions']['opening']
        send('key', 'Down')
        visible_action(opening, 'system:workspace.4', 'wide')
        resize(*narrow)
        point = visible_action(opening, 'system:workspace.4', 'short')
        assert shell()['catalog_query'] == '> switch desktop 4'
        if not desk.remote:
            access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            actor = access(desk.session, run)
            try:
                actor.node('Desktop Actions', 'dialog')
                actor.node('Search desktop actions', 'text')
                actor.node('Switch to Desktop 4', 'list item', focused=True)
                record('the short popup exposes the desktop action dialog, search and focused row to AT-SPI')
            finally:
                actor.close()
            capture(desk.session['display'], desk.session['xauthority'],
                    run/'short-desktop-action.png', desk.session['host_window'])
        reply = apply('Switch to Desktop 4', 'switch', lambda s: s['active'] == '4',
                      point=None if desk.remote else point)
        assert reply['action']['workspace'] == '4'
        record('the same selected action stays visible through resize and switches only to Desktop 4')

        action('> undo', 'system:undo')
        opening = shell()['switcher_ui']['catalog_actions']['opening']
        send('key', 'Down')
        visible_action(opening, 'system:undo', 'undo')
        reply = apply('Undo Switch to Desktop 4', 'switch', lambda s: s['active'] == '1')
        assert reply['action']['workspace'] == '1'
        wait(lambda: (window := desk.window('org.luma.Probe')) and window['id'] == notes['id'],
             'the original Notes returns after undo')
        record('the visible Undo result returns to Desktop 1 and the same Notes window')

        def toggle_quiet(enabled):
            mode = 'on' if enabled else 'off'
            key = f'system:dnd.{mode}'
            feedback = f'Do Not Disturb is {mode}. Undo setting.'
            action(f'> turn {mode} do not disturb', key)
            opening = shell()['switcher_ui']['catalog_actions']['opening']
            previous = shell()['system_actions']['last']['action_id']
            send('key', 'Down')
            visible_action(opening, key, 'quiet_before' if enabled else 'quiet_off_before')
            send('key', 'Return')

            def quiet_applied():
                view = shell()['system_actions']
                last = view['last'] or {}
                return (last.get('action_id') != previous and last.get('notification_status') == 'applied'
                        and last['action'] == {'type': 'notification_quiet', 'enabled': enabled}
                        and last['consumed'] and view['feedback'] == feedback)

            wait(quiet_applied, 'the original notification action was acknowledged and reports its state')
            assert preference.read_bytes() == (b'1\n' if enabled else b'0\n')
            status = visible_feedback(opening, key, 'quiet_after' if enabled else 'quiet_off_after', feedback)
            if enabled and not desk.remote:
                capture(desk.session['display'], desk.session['xauthority'],
                        run/'short-desktop-action-feedback.png', desk.session['host_window'])
            return status

        quiet_status = toggle_quiet(True)
        record('Do Not Disturb reports its outcome in the same short popup with the original action still visible')
        if short_height == 240:
            send('key', 'Up')
            wait(ready, 'Up returns to the same search field')
            toggle_quiet(False)
            record('turning Do Not Disturb back off shows its new state without covering the selected action')
            send('key', 'Up')
            action('> undo', 'system:undo')
            undo_opening = shell()['switcher_ui']['catalog_actions']['opening']
            previous = shell()['system_actions']['last']['action_id']
            send('key', 'Down')
            visible_action(undo_opening, 'system:undo', 'quiet_undo')
            send('key', 'Return')
            def quiet_undone():
                view = shell()['system_actions']
                last = view['last'] or {}
                return (last.get('action_id') != previous and last.get('notification_status') == 'applied'
                        and last['action'] == {'type': 'notification_quiet', 'enabled': True}
                        and view['feedback'] == 'Do Not Disturb is on.')

            wait(quiet_undone, 'the visible compact Undo restores the prior preference')
            assert preference.read_bytes() == b'1\n'
            record('the compact Undo row stays visible and restores the previously persisted Quiet setting')
            if not ready():
                send('key', 'Up')
            wait(ready, 'the same search accepts another desktop action')
            action('> show desktop', 'system:desktop.show')
            apply('Show Desktop', 'show_desktop', lambda s: s['desktop_shown'])
            action('> switch desktop 4', 'system:workspace.4')
            suffix = ' · Undo unavailable for this switch from Show Desktop.'
            apply('Switch to Desktop 4', 'switch', lambda s: s['active'] == '4' and not s['desktop_shown'],
                  feedback_suffix=suffix)
            action('> switch desktop 1', 'system:workspace.1')
            opening = shell()['switcher_ui']['catalog_actions']['opening']
            send('key', 'Down')
            feedback = 'Completed: Switch to Desktop 4' + suffix
            visible_feedback(opening, 'system:workspace.1', 'switch_feedback', feedback)
            resize(1280, 800)
            resize(*narrow)
            status = visible_feedback(opening, 'system:workspace.1', 'switch_feedback_after_resize', feedback)
            assert state()['active'] == '4'
            if not desk.remote:
                assert status['height'] > quiet_status['height'], 'the longer feedback wraps on the short native output'
                capture(desk.session['display'], desk.session['xauthority'],
                        run/'short-desktop-action-wrapped-feedback.png', desk.session['host_window'])
            record('the original workspace action and longer feedback stay visible together across resizing')
        return

    query('> switch desktop 99')
    wait(matches, 'nonexistent desktop does not resolve to a command')
    send('key', 'Return')
    assert state()['active'] == '1' and not shell()['system_actions']['last']
    record('an invalid workspace argument produces no executable result')

    assert desk.state()['session_lock_available'] is False
    query('> lock screen')
    wait(matches, 'the selected session has no locker')
    record('Lock Screen is omitted when the session has no configured locker')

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
    wait(lambda: matches('system:desktop.show', 'system:workspace.4', 'system:dnd.off', 'system:dnd.on',
                         'system:undo'), 'action list renders')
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

    def notification_state():
        return shell().get('top_panel', {}).get('notification_center', {}).get('quiet')

    def apply_quiet(enabled, *, status='applied', assist=None, click=False, undo=False):
        verb = 'On' if enabled else 'Off'
        label = 'Undo Do Not Disturb setting' if undo else f'Turn {verb} Do Not Disturb'
        if undo:
            action('> undo', 'system:undo')
        else:
            action('> ' + label.lower(), 'system:dnd.' + verb.lower())
        previous = (shell()['system_actions'].get('last') or {}).get('action_id')
        if assist is not None:
            assist.press(label, 'list item')
        elif click:
            box = wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'notification action geometry')
            desk.click(wait(dock, 'Dock owning the notification action'), box)
        else:
            send('key', 'Return')

        def finished():
            row = shell()['system_actions'].get('last') or {}
            return row if (row.get('action_id') != previous and row.get('notification_status') == status
                           and notification_state() is enabled) else None

        applied = wait(finished, f'notification service acknowledges {label}')
        assert applied['action'] == {'type': 'notification_quiet', 'enabled': enabled}
        assert applied['status'] == 'accepted' and applied['consumed'] and applied['action_state'] == 'submitted'
        assert shell()['catalog_popup_visible'], 'The service action keeps the Launcher open for feedback'
        if status in ('applied', 'unchanged'):
            assert preference.read_bytes() == (b'1\n' if enabled else b'0\n')
            feedback = shell()['system_actions']['feedback']
            mode = 'on' if enabled else 'off'
            expected = (f'Do Not Disturb is {mode}.' if status == 'applied'
                        else f'Do Not Disturb is already {mode}.')
            if status == 'applied' and not undo:
                expected += ' Undo setting.'
            assert feedback == expected, feedback
        else:
            assert preference.is_dir() and 'Could not save' in shell()['system_actions']['feedback']
        return applied

    action('> turn on do not disturb', 'system:dnd.on')
    send('keydown', 'Return')
    try:
        wait(lambda: shell()['system_actions']['pending'] == 1, 'held notification action press')
        query('> switch desktop 99')
        wait(lambda: matches() and shell()['system_actions']['pending'] == 0, 'edited query retires the press')
    finally:
        send('keyup', 'Return')
    assert notification_state() is False and not preference.exists()
    record('editing the query during a held Return cannot change the notification preference')

    async def banners():
        sys.path.insert(0, str(verify()))
        from dbus_next import Message, MessageType
        from dbus_next.aio import MessageBus
        owner = await MessageBus(bus_address=desk.session['dbus_address']).connect()

        async def notify(title):
            message = Message(destination='org.freedesktop.Notifications', path='/org/freedesktop/Notifications',
                              interface='org.freedesktop.Notifications', member='Notify', signature='susssasa{sv}i',
                              body=['Launcher fixture', 0, '', title, '', [], {}, 0])
            reply = await asyncio.wait_for(owner.call(message), 6)
            assert reply.message_type == MessageType.METHOD_RETURN, reply.body

        def banner():
            return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'notification' and w['visible']), None)

        actor = None
        try:
            await notify('Original banner before Launcher action')
            wait(banner, 'visible D-Bus notification before enabling Quiet')
            row = apply_quiet(True)
            assert row['actor'] == 'input'
            wait(lambda: not banner(), 'enabling Quiet withdraws the original banner')
            await notify('Suppressed during Launcher Quiet')
            assert not banner()
            record('authorized keyboard action persists Quiet and withdraws the original session banner')

            session = desk.session
            time.sleep(.15)
            capture(session['display'], session['xauthority'], run/'notification-system-action.png', session['host_window'])
            wait(lambda: matches('system:dnd.on'), 'the explicit On search retains the same command')
            before = preference.stat()
            apply_quiet(True, status='unchanged')
            assert preference.stat().st_ino == before.st_ino and not banner()
            record('repeating Turn On confirms the current value without rewriting the preference or selecting Turn Off')
            if not desk.remote:
                Access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = Access(desk.session, run)
                wait(lambda: actor.request('locate'), 'AT-SPI Shell registration for notifications')
            row = apply_quiet(False, assist=actor, click=bool(desk.remote), undo=True)
            assert row['actor'] == ('input' if desk.remote else 'native_accessibility')
            assert not banner()
            query('> undo')
            wait(matches, 'a completed preference undo cannot be replayed')
            await notify('New banner after Launcher Quiet ends')
            wait(banner, 'a new D-Bus banner appears after undoing the preference')
            record('native AT-SPI or authenticated RFB pointer undoes the saved preference once without replaying earlier banners')

            preference.unlink()
            preference.mkdir()
            if not ready():
                send('key', 'Escape')
            apply_quiet(True, status='save_failed')
            wait(lambda: not banner(), 'failed preference save still suppresses current session banners')
            wait(lambda: 'Could not save' in shell()['switcher_ui']['catalog_actions']['error'],
                 'Launcher presents the broker persistence failure')
            query('> undo')
            wait(matches, 'a session-only change does not offer persisted preference undo')
            record('Launcher reports a preference write failure while Quiet takes effect in the session')
            preference.rmdir()
            apply_quiet(False)
            record('a subsequent typed action restores persisted delivery after the write fault clears')
        finally:
            if actor is not None:
                actor.close()
            owner.disconnect()
            await owner.wait_for_disconnect()

    asyncio.run(banners())


def exercise_preference_revision(product, preference, record):
    broker_type = runpy.run_path(str(product/'scripts/notification_service.py'))['NotificationBroker']
    bus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', '--print-address=1'], stdout=subprocess.PIPE)
    broker = None
    try:
        assert select.select([bus.stdout], [], [], 5)[0], 'private notification bus address'
        address = bus.stdout.readline().decode().strip()
        broker = broker_type(address, preference)
        assert broker.loop is not None
        client, server = socket.socketpair()
        with client:
            broker.attach(server)
            client.settimeout(5)
            with client.makefile('rwb') as wire:
                original = json.loads(wire.readline())
                revision = original['quiet_revision']
                assert original['quiet'] is False

                def send(**message):
                    wire.write(json.dumps(message).encode() + b'\n')
                    wire.flush()

                def reply(identity):
                    snapshots = []
                    while True:
                        message = json.loads(wire.readline())
                        if message.get('event') == 'quiet_result':
                            assert message['id'] == identity
                            return message, snapshots
                        snapshots.append(message)

                send(operation='set_quiet', enabled=True)
                send(operation='set_quiet', enabled=False)
                identity = '1'*32
                send(operation='set_quiet_if', enabled=True, revision=revision, id=identity)
                rejected, snapshots = reply(identity)
                assert rejected['status'] == 'stale' and preference.read_bytes() == b'0\n'
                if not snapshots or snapshots[-1]['quiet'] is not False:
                    snapshots.append(json.loads(wire.readline()))
                latest = snapshots[-1]
                assert latest['quiet'] is False and latest['quiet_revision'] != revision
                identity = '2'*32
                send(operation='set_quiet_if', enabled=True, revision=latest['quiet_revision'], id=identity)
                changed, _ = reply(identity)
                assert changed['status'] == 'applied' and changed['previous'] is False
                assert changed['revision'] != latest['quiet_revision'] and preference.read_bytes() == b'1\n'
                send(operation='set_quiet', enabled=False)
                send(operation='set_quiet', enabled=True)
                identity = '3'*32
                send(operation='set_quiet_if', enabled=False, revision=changed['revision'], id=identity)
                assert reply(identity)[0]['status'] == 'stale' and preference.read_bytes() == b'1\n'
        record('the broker returns the previous preference and rejects old undo after intervening changes')
    finally:
        if broker is not None:
            broker.close()
        bus.terminate()
        bus.communicate(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--short-output', action='store_true', help='shrink a live desktop action and execute its visible undo')
    parser.add_argument('--short-height', type=int, choices=(240, 280),
                        help='native output height for --short-output (default: 280)')
    args = parser.parse_args()
    if args.short_height is not None and not args.short_output:
        parser.error('--short-height requires --short-output')
    base = ROOT/'.local/verification'/f'system-actions-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = base/'home', base/'session', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    storage = SessionProfile(profile)
    (profile/'state/workspaces.json').write_text(json.dumps({'version':1, 'ids':[1,4], 'active':1, 'next':5}))
    storage.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    paths = [Path(__file__).resolve(), ROOT/'crates/luma-compositor/src/shell_actions.rs',
             ROOT/'scripts/notification_service.py',
             *[ROOT/'shell'/name for name in ('main.py', 'Shell.qml', 'launch_owners.py', 'switcher_actions.py',
                                             'workspace_actions.py', 'system_actions.py', 'notifications.py')]]
    product, bundle = ROOT, None
    options = dict(extra_args=('--profile', args.profile))
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, launcher=[sys.executable, str(ROOT/'scripts/releasectl.py'),
                       '--store', str(releases.store), 'launch', '--bundle', name, '--'])
    result = dict(passed=False, remote=args.remote_input, checks=[], short_output={} if args.short_output else None,
                  source_sha256={
        str(p.relative_to(ROOT)): hashlib.sha256((product/p.relative_to(ROOT)).read_bytes()).hexdigest()
        for p in paths})
    if bundle:
        result['installed_bundle'] = dict(name=name, commit=bundle['commit'], payload_sha256=bundle['payload']['sha256'])

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON':'1', 'GSETTINGS_BACKEND':'memory'}
        with HELPERS['launch'](run, home, profile, remote=args.remote_input, extra_env=environment,
                               **options) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if bundle:
                checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
                checks['verify_compositor'](session, product, bundle)
                checks['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                record('real compositor and Shell processes use the sealed installation')
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), record,
                             profile/'config/luma/notification-quiet', short_output=result['short_output'],
                             short_height=args.short_height or 280)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        if bundle:
            assert releases.validate(name) == (product, bundle)
            result['installed_bundle']['sealed_after_run'] = True
        if not args.short_output:
            exercise_preference_revision(product, base/'broker-fixture/notification-quiet', record)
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
