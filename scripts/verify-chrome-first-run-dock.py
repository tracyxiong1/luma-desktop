#!/usr/bin/env python3
"""Check the Google Chrome first-run window or warm desktop actions in Luma."""
import argparse
import base64
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DESKTOP_ID = 'google-chrome.desktop'


def exercise(desk, result):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def snapshot():
        state = desk.state()
        window = next((window for window in state['windows'] if window['role'] == 'application'
                       and window['backend'] == 'wayland' and window['mapped'] and window['active']
                       and window['app_id'] == '' and window.get('launch_instance_generation')), None)
        if window is None:
            return None
        diagnostic = shell()
        dock = next((row for row in diagnostic.get('dock_applications', [])
                     if window['id'] in row['window_ids']), None)
        catalog = next((row for row in diagnostic.get('application_catalog', [])
                        if row['desktop_id'] == DESKTOP_ID), None)
        launches = SESSION['read'](desk.run/'application-service-state.json').get('launches', [])
        launch = next((row for row in launches if row['desktop_id'] == DESKTOP_ID and row['pid'] == window['pid']
                       and row['instance_generation'] == window['launch_instance_generation']), None)
        if not dock or not catalog or not launch:
            return None
        return window, dock, catalog, launch

    notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes is visible')
    desk.request_app(DESKTOP_ID, query="chrome")
    window, dock, catalog, launch = wait(snapshot, 'the real Chrome setup dialog appears in the Dock', 20)
    executable = Path('/proc', str(window['pid']), 'exe').resolve(strict=True)
    assert executable == Path('/opt/google/chrome/chrome').resolve(strict=True), executable
    result['checks'].append('typing chrome and pressing Return launches the system Google Chrome executable')
    result['window'] = {key: window[key] for key in ('id', 'title', 'backend', 'app_id', 'launch_instance_generation')}
    result['dock'] = {key: dock[key] for key in ('id', 'name', 'desktop_id', 'identity_source', 'icon_url',
                                             'entry_fingerprint', 'desktop_actions', 'window_ids')}
    assert window['title'].startswith('Google Chrome') and window['title'] != launch['name'], result['window']
    assert dock['name'] == launch['name'] and catalog.get('icon'), (result['dock'], catalog)
    icon_key = base64.urlsafe_b64encode(catalog['icon'].encode()).decode().rstrip('=')
    assert dock['icon_url'] == f'image://application-icons/{icon_key}', result['dock']
    assert dock['identity_source'] == 'window' and dock['desktop_id'] is None
    assert not dock['entry_fingerprint'] and not dock['desktop_actions']
    result['checks'].append('the anonymous setup dialog has the launch name and icon, with its own window identity')

    def running():
        current = snapshot()
        if current and current[3]['state'] == 'running' and current[2]['state'] == 'running':
            return current

    _, _, catalog, launch = wait(running, 'Launcher reports an existing Chrome window', 5)
    assert catalog['detail'] == 'Running' and launch['window_ids'] == [window['id']]
    assert not launch['application_ids'] and not catalog['application_ids']
    result['launcher_status'] = {key: launch[key] for key in ('state', 'detail', 'window_ids', 'application_ids')}
    result['checks'].append('the visible setup window counts as running without desktop-entry grouping')

    activate_window(desk.control, desk.run, notes['id'], desk.send)
    desk.request_app(DESKTOP_ID)
    current, _, _, reopened = wait(running, 'Launcher opens the existing setup window')
    assert current['id'] == window['id'] and reopened['instance'] == launch['instance']
    result['checks'].append('Launcher returns to the same setup window and process')

    activate_window(desk.control, desk.run, notes['id'], desk.send)
    result['reactivation'] = activate_window(desk.control, desk.run, window['id'], desk.send)
    result['reactivation']['input'] = result['input']
    current, row, _, _ = wait(snapshot, 'the same Chrome dialog regains focus through the Dock')
    assert (current['id'], row['id'], row['name']) == (window['id'], dock['id'], dock['name'])
    result['checks'].append('the displayed Chrome item returns to the original setup window')

    # Anonymous first-run windows have no desktop ID. Verify the supplied
    # application artwork actually reaches the button we just clicked.
    x, y = (result['reactivation'][axis] for axis in ('x', 'y'))
    def chrome_artwork():
        image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        tile = image.crop((x-28, y-34, x+28, y+28))
        tile.save(desk.run/'chrome-dock.png')
        counts = dict(red=0, green=0, yellow=0, blue=0)
        for j in range(tile.height):
            for i in range(tile.width):
                r, g, b = tile.getpixel((i, j))
                if j < 28 and r > 175 and g < 120 and b < 110:
                    counts['red'] += 1
                if i < 28 and g > r+45 and g > b+35:
                    counts['green'] += 1
                if i >= 28 and r > 180 and g > 130 and b < 95:
                    counts['yellow'] += 1
                if 16 <= i < 40 and 18 <= j < 46 and b > r+70 and b > g+35:
                    counts['blue'] += 1
        result['icon_pixels'] = counts
        return min(counts.values()) >= 30

    wait(chrome_artwork, 'Chrome artwork on the reactivated Dock button')
    result['checks'].append('the clicked Dock button renders the Chrome colors around a blue center')

    desk.send('key', 'Escape')

    def closed():
        diagnostic = shell()
        entry = next((item for item in diagnostic.get('application_catalog', [])
                      if item['desktop_id'] == DESKTOP_ID), None)
        if not entry or entry['state'] != 'exited':
            return None
        if any(item['name'] == launch['name'] for item in diagnostic.get('dock_applications', [])):
            return None
        return next((item for item in SESSION['read'](desk.run/'application-service-state.json').get('launches', [])
                     if item['instance'] == launch['instance'] and item['execution_state'] == 'exited'), None)

    ended = wait(closed, 'canceling Chrome setup returns the Launcher to Open and clears the Dock')
    assert ended['state'] == 'exited' and ended['exit_code'] == 28
    assert ended['detail'] == 'Chrome setup was not completed'
    result['setup_exit'] = {key: ended[key] for key in ('state', 'detail', 'exit_code')}
    result['checks'].append('canceling setup clears the Dock without a launch failure and records exit code 28')

    desk.request_app(DESKTOP_ID)
    new, _, _, restarted = wait(running, 'Chrome setup can be opened again after cancellation')
    assert new['id'] != window['id'] and restarted['instance'] != launch['instance']
    result['checks'].append('opening Chrome again starts a new setup attempt')


def exercise_window_actions(desk, result):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def windows():
        return {w['id']: w for w in desk.state()['windows']
                if w['app_id'] == 'google-chrome' and w['mapped'] and w['buffer']}

    def choose(action):
        total = int(desk.state()['launch_intents']['total_accepted'])
        desk.send('key', 'Super_L+F6')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'Launcher keyboard entry')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'Launcher has focus')
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', DESKTOP_ID)
        wait(lambda: [row['desktop_id'] for row in shell().get('filtered_catalog', [])] == [DESKTOP_ID],
             'the system Chrome entry')
        desk.send('key', 'Down', 'Right')
        wait(lambda: [row.get('desktop_action') for row in shell().get('filtered_catalog', [])]
             == ['new-window', 'new-private-window'], 'the declared Chrome actions')
        if action == 'new-private-window':
            desk.send('key', 'Down')
        desk.send('key', 'Return')
        wait(lambda: int(desk.state()['launch_intents']['total_accepted']) == total + 1
             and not shell().get('catalog_popup_visible'), 'the action is accepted and its Launcher closes')

    def new_window(previous):
        window = wait(lambda: next((w for wid, w in windows().items() if wid not in previous), None),
                      'the original Chrome process opens another window', 12)
        assert (window['pid'], window['launch_instance_generation']) == identity
        return window

    # Skip onboarding in the test profile. The desktop ID, binary, startup
    # metadata and desktop action commands are the shipped ones.
    entry = Path('/usr/share/applications')/DESKTOP_ID
    stock = entry.read_text()
    ordinary_exec = 'Exec=/usr/bin/google-chrome-stable %U'
    assert stock.splitlines().count(ordinary_exec) == 1
    override = desk.run/'data/applications'/DESKTOP_ID
    override.write_text(stock.replace(ordinary_exec, 'Exec=/usr/bin/google-chrome-stable --no-first-run %U', 1))
    notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes is visible')
    original = desk.open_app('Google Chrome', 'google-chrome', desktop_id=DESKTOP_ID)
    original = wait(lambda: w if (w := windows().get(original['id'])) and w['launch_instance_generation']
                    else None, 'the session identifies the original Chrome window')
    identity = (original['pid'], original['launch_instance_generation'])
    home_workspace = original['workspace']

    def check_actions(workspace, report):
        for action, incognito in (('new-window', False), ('new-private-window', True)):
            previous = set(windows())
            choose(action)
            window = new_window(previous)
            event = report[action] = {'id': window['id'], 'title': window['title']}
            assert ('Incognito' in event['title']) == incognito, event
            wait(lambda: windows()[window['id']]['active'], 'the new Chrome window takes keyboard focus', 5)
            state = desk.state()
            current = {w['id']: w for w in state['windows']}
            event.update(workspace=current[window['id']]['workspace'],
                         active_workspace=state['workspaces']['active'],
                         original_workspace=current[original['id']]['workspace'],
                         original_visible=current[original['id']]['visible'])
            assert event['workspace'] == event['active_workspace'] == workspace, event
            assert event['original_workspace'] == home_workspace, event
            if workspace != home_workspace:
                assert not event['original_visible'], event
            desk.send('key', 'ctrl+w')
            wait(lambda: set(windows()) == previous, 'Ctrl+W closes only the newly focused Chrome window')
            result['checks'].append(f'{action} opens a focused window from the original Chrome process on Desktop {workspace}')

    result['actions'] = {}
    check_actions(home_workspace, result['actions'])

    create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
    create_workspace(desk)
    other_workspace = desk.state()['workspaces']['active']
    assert other_workspace != home_workspace and not windows()[original['id']]['visible']
    result['other_workspace_actions'] = {}
    check_actions(other_workspace, result['other_workspace_actions'])

    desk.request_app(DESKTOP_ID, query='google chrome')
    wait(lambda: windows()[original['id']]['active'], 'the ordinary Open brings the existing Chrome window forward')
    assert windows()[original['id']]['workspace'] == desk.state()['workspaces']['active'] == home_workspace
    assert set(windows()) == {original['id']}, list(windows())
    result['checks'].append('searching google chrome returns to the original desktop without a duplicate window')

    previous = set(windows())
    with os.fdopen(os.pidfd_open(original['pid']), 'rb') as owner:
        signal.pidfd_send_signal(owner.fileno(), signal.SIGSTOP)
        try:
            choose('new-window')
            activate_window(desk.control, desk.run, notes['id'], desk.send)
        finally:
            signal.pidfd_send_signal(owner.fileno(), signal.SIGCONT)
    late = new_window(previous)
    time.sleep(.5)
    assert not windows()[late['id']]['active'] and desk.window('org.luma.Probe')['active']
    result['checks'].append('a delayed Chrome window leaves a newer Notes selection focused')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--window-actions', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--report-dir', type=Path, required=True)
    args = parser.parse_args()
    run = args.report_dir.resolve()
    run.mkdir(mode=0o700)
    product, launcher = ROOT, None
    result = {'passed': False, 'checks': [], 'input': 'authenticated RFB' if args.remote_input else 'native XTEST'}
    if args.installed_bundle:
        path, name = args.installed_bundle
        store = Releases(Path(path))
        product, bundle = store.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(store.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = {'name': name, 'commit': bundle['commit']}
    result['shell_sha256'] = hashlib.sha256((product/'shell/main.py').read_bytes()).hexdigest()
    try:
        result['chrome'] = subprocess.check_output(['/usr/bin/google-chrome-stable', '--version'],
                                                    text=True, timeout=5).strip()
        with tempfile.TemporaryDirectory(prefix='luma-chrome-first-run-') as temporary:
            home = Path(temporary)
            env = {'CHROME_CONFIG_HOME': str(home/'config'), 'CHROME_USER_DATA_DIR': str(home/'chrome'),
                   'LANG': 'C.UTF-8'}
            with SESSION['launch'](run/'live', home, None, remote=args.remote_input, extra_env=env,
                                   extra_args=('--profile', 'release') if launcher is None else (),
                                   session_root=product, launcher=launcher) as (_, session), ExitStack() as stack:
                control = stack.enter_context(ControlClient(session['runtime']))
                remote = RemoteInput(session, run/'live', control) if args.remote_input else None
                if remote:
                    stack.callback(remote.close, control)
                desktop = SESSION['Desktop'](run/'live', session, control, remote)
                (exercise_window_actions if args.window_actions else exercise)(desktop, result)
                result['compositor_sha256'] = session['compositor_build']['sha256']
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(run, flush=True)


if __name__ == '__main__':
    main()
