#!/usr/bin/env python3
"""Verify the session's recently closed Dock apps through live desktop input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import signal
import tempfile

from application_model import install_fixture_entry
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.LauncherProbe'
SETTINGS = 'org.luma.Settings'
ENTRIES = tuple(f'org.luma.RecentDockProbe{number}.desktop' for number in range(1, 5))
HEADLESS = 'org.luma.RecentDockHeadless.desktop'


def recent_target(desk, desktop_id):
    state = SESSION['read'](desk.run/'shell-state.json')
    row = next((row for row in state.get('dock_applications', [])
                if row['desktop_id'] == desktop_id and row['recent']), None)
    if not row:
        return None
    controls = state.get('switcher_ui', {}).get('dock_controls', [])
    button = next((item['geometry'] for item in controls
                   if item['key'] == f'application:{row["id"]}' and item['in_view']), None)
    dock = next((item for item in desk.state()['windows'] if item['shell_panel'] == 'dock'
                 and item['visible'] and item['buffer']), None)
    return (row, button, dock) if dock and button else None


def reopen_files_placement(desk, profile, record):
    placement = runpy.run_path(str(ROOT/'scripts/verify-window-placement.py'))
    desktops = placement['workspace']
    files_id = 'org.luma.Files.desktop'
    state_log = desk.run/'shell-state.json'

    def ui():
        return SESSION['read'](state_log).get('switcher_ui', {})

    wait(lambda: presented_shell(desk.control, desk.run), 'the initial Dock is presented')
    desk.send('key', 'Super_L+F6')
    wait(lambda: desk.state()['dock_keyboard']['active'] and ui().get('dock_focus') == 'launcher',
         'the Dock keyboard session focuses Launcher')
    desk.send('key', 'space')
    wait(lambda: ui().get('catalog_popup_native_focused'), 'the keyboard opens the actual Launcher')
    desk.send('type', '--clearmodifiers', '--', files_id)
    wait(lambda: ui().get('catalog_actions', {}).get('result_desktop_id') == files_id, 'Launcher selects Files')
    desk.send('key', 'Return')
    original = wait(lambda: desk.window('org.luma.Files'), 'Launcher starts Files')
    workspace = original['workspace']
    path = profile/'state/window-placements.json'
    area = desk.state()['outputs'][0]['work_area']

    def move_and_close(window, dx, dy):
        x, y, width, height = placement['rect'](window)
        preferred = [x+dx, y+dy, width, height]
        title = wait(lambda: placement['diagnostic'](desk).get('chrome', {}).get('drag'), 'the Files titlebar is presented')
        placement['drag'](desk, title, dx, dy, window=window)
        wait(lambda: (moved := placement['current'](desk)) and moved['id'] == window['id']
             and placement['rect'](moved) == preferred, 'the original Files window moves through its actual titlebar')
        saved = placement['saved'](desk, path, lambda p: str(p['workspace']) == workspace
                                   and placement['rect'](p) == preferred)
        wait(lambda: any(item['desktop_id'] == files_id and window['id'] in item['window_ids']
                         for item in SESSION['read'](state_log).get('launches', [])),
             'the worker observes the managed Files window')
        desk.send('key', 'ctrl+q')
        wait(lambda: not placement['current'](desk), 'Files closes its original window')
        wait(lambda: recent_target(desk, files_id), 'Files appears as a recently closed app')
        return saved

    def reopen(old_id, expected):
        _, button, dock = wait(lambda: recent_target(desk, files_id), 'the recent target is available on the other workspace')
        desk.click(dock, button)
        restored = wait(lambda: new if (new := placement['current'](desk)) and new['active']
                        and desk.state()['workspaces']['active'] == workspace else None,
                        'the recent launch activates Files on the saved workspace')
        assert restored['id'] != old_id and restored['workspace'] == workspace
        assert placement['rect'](restored) == expected, (placement['rect'](restored), expected)
        return restored

    saved = move_and_close(original, 73, 21)
    x, y, width, height = placement['rect'](saved)
    fitted = [max(area['x'], min(x, area['x']+area['width']-width)),
              max(area['y'], min(y, area['y']+area['height']-height)), width, height]
    assert fitted != placement['rect'](saved)
    desktops.choose(desk, 'New Desktop')
    other = wait(lambda: active if (active := desk.state()['workspaces']['active']) != workspace else None,
                 'the actual desktops menu selects the new workspace')
    restored = reopen(original['id'], fitted)
    placement['saved'](desk, path, lambda current: current == saved)
    record('a recent launch returns to the saved workspace and fits an off-edge rectangle without replacing the preference',
           origin_workspace=workspace, launch_workspace=other, saved=saved, fitted=fitted)

    saved = move_and_close(restored, -73, -21)
    desktops.choose(desk, f'Switch to Desktop {other}')
    wait(lambda: desk.state()['workspaces']['active'] == other, 'the other workspace is active again')
    reopened = reopen(restored['id'], placement['rect'](saved))
    record('a recent launch restores the exact floating geometry when the saved rectangle fits',
           origin_workspace=workspace, launch_workspace=other, saved=saved,
           original_window=restored['id'], reopened_window=reopened['id'])


def exercise(desk, preferences, pin_file, record):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def rows():
        return shell().get('dock_applications', [])

    def recents():
        return [row['desktop_id'] for row in rows() if row['recent']]

    def view():
        return shell().get('switcher_ui', {})

    def window_for(desktop_id):
        state = desk.state()
        matches = {app['id'] for app in state['applications'] if app['desktop_id'] == desktop_id}
        return next((window for window in state['windows'] if window['application'] in matches
                     and window['visible'] and window['mapped'] and window['buffer']), None)

    def launch(desktop_id):
        desk.request_app(desktop_id)
        return wait(lambda: window_for(desktop_id), f'{desktop_id} opens its managed window')

    def quit_app(desktop_id, window):
        wait(lambda: (current := window_for(desktop_id)) and current['id'] == window['id'] and current['active'],
             'the intended window has actual input focus')
        wait(lambda: any(item['desktop_id'] == desktop_id and window['id'] in item['window_ids']
                         for item in shell().get('launches', [])), 'the application service observes the mapped window')
        desk.send('key', 'ctrl+q')
        wait(lambda: not window_for(desktop_id) and any(item['desktop_id'] == desktop_id and item['state'] == 'exited'
             for item in shell().get('launches', [])), f'{desktop_id} exits normally')

    def settings():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def toggle(expected):
        desk.control_click('display-settings.json', SETTINGS, 'appearance')
        wait(lambda: settings().get('section') == 'appearance', 'Appearance is presented')
        for _ in range(20):
            state = wait(lambda: value if not (value := settings()).get('scrolling') else None,
                         'Appearance stops scrolling')
            button, viewport = state['dock_recent_apps_control'], state['viewport']
            window = desk.window(SETTINGS)
            if viewport['y'] <= button['y'] and button['y']+button['height'] <= viewport['y']+viewport['height']:
                desk.click(window, button)
                break
            step = 4 if button['y'] < viewport['y'] else 5
            offset, scale = window['geometry_offset'], desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((window['x']-offset['x']+viewport['x']+viewport['width']/2)*scale),
                      round((window['y']-offset['y']+viewport['y']+viewport['height']/2)*scale), 'click', step)
            wait(lambda: settings()['content_y'] != state['content_y'], 'Appearance scrolls toward the Dock option')
        else:
            raise AssertionError('The Dock option is clipped')
        wait(lambda: settings()['dock_recent_apps'] is expected
             and SESSION['read'](preferences).get('dock_recent_apps', False) is expected,
             'the visible option applies and saves its value')

    wait(lambda: presented_shell(desk.control, desk.run), 'the initial Dock is presented')
    first=launch(ENTRIES[0])
    quit_app(ENTRIES[0], first)
    assert not recents() and 'dock_recent_apps' not in SESSION['read'](preferences)
    desk.open_app('System Settings', SETTINGS)
    toggle(True)
    wait(lambda: recents() == [ENTRIES[0]], 'the closed app is shown after enabling the option')
    record('older profiles default to off and the real Appearance control reveals the closed app')

    for desktop_id in ENTRIES[1:]:
        quit_app(desktop_id, launch(desktop_id))
    latest = list(reversed(ENTRIES[-3:]))
    wait(lambda: recents() == latest, 'only the last three closed apps appear, newest first')
    assert [row['desktop_id'] for row in rows()[-3:]] == latest
    desk.request_app(HEADLESS)
    wait(lambda: any(launch['desktop_id'] == HEADLESS and launch['state'] == 'exited'
         for launch in shell().get('launches', [])), 'the managed headless process exits')
    assert recents() == latest
    record('four real windowed app exits are deduplicated and bounded; a headless exit leaves the order intact', order=latest)

    old, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run), 'the original Dock is presented')
    send_owned(old['shell_pid'], signal.SIGKILL)
    replacement, _, _, new_generation = wait(
        lambda: presented_shell(desk.control, desk.run, previous=old['shell_pid']), 'the replacement Dock is presented', 20)
    assert int(new_generation) > int(generation) and replacement['compositor_pid'] == old['compositor_pid']
    wait(lambda: recents() == latest, 'the replacement Dock restores the live session history')
    record('the current session keeps its order across a Shell replacement')

    row, button, dock = wait(lambda: recent_target(desk, latest[0]), 'the newest closed app has a visible Dock target')
    desk.click(dock, button)
    reopened = wait(lambda: window_for(latest[0]), 'clicking the recent entry opens the original application')
    wait(lambda: latest[0] not in recents() and sum(item['desktop_id'] == latest[0] for item in rows()) == 1,
         'reopening leaves only the running app')
    assert any(item['desktop_id'] == latest[0] and item['id'] == row['id'] for item in rows())
    record('a real click reopens the exact app and keeps its Dock identity without duplication')
    quit_app(latest[0], reopened)

    def choose_recent_action(action):
        row, button, dock = wait(lambda: recent_target(desk, latest[0]), 'the app has a recent Dock entry')
        scale = desk.state()['outputs'][0]['scale']
        offset = dock['geometry_offset']
        x, y = dock['x']-offset['x'], dock['y']-offset['y']
        desk.send('mousemove', round((x+button['x']+button['width']/2)*scale),
                  round((y+button['y']+button['height']/2)*scale), 'click', 3)

        def menu():
            return next((item for item in view().get('window_menus', [])
                         if item['dock_id'] == row['id'] and item['native_focused']), None)

        opened = wait(menu, 'the recent app menu opens')
        assert opened['open_action']['visible'] and opened['pin_action']['visible']
        for _ in range(4):
            current = menu()
            if current and current[action]['focused']:
                break
            desk.send('key', 'Tab')
            wait(lambda: (item := menu()) and any(item[key]['focused'] != current[key]['focused']
                 for key in ('open_action', 'pin_action')), 'the next menu action gets focus')
        wait(lambda: (item := menu()) and item[action]['focused'], f'{action} has focus')
        desk.send('key', 'Return')

    choose_recent_action('open_action')
    opened = wait(lambda: window_for(latest[0]), 'Open in the original recent menu starts the application')
    assert opened['id'] != reopened['id']
    quit_app(latest[0], opened)
    choose_recent_action('pin_action')
    wait(lambda: rows() and rows()[0]['desktop_id'] == latest[0] and rows()[0]['pinned']
         and latest[0] not in recents(), 'pinning moves the entry to the pinned section')
    assert SESSION['read'](pin_file)['entries'] == [latest[0]]
    record('keyboard Open in the recent-entry menu starts the exact app; Pin leaves only the persistent entry')
    toggle(False)
    wait(lambda: not recents() and rows()[0]['pinned'], 'disabling recents leaves the persistent pin')
    record('turning off recent apps hides the session entries and keeps the explicit pin')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--restore-files-position', action='store_true',
                        help='open a recently closed Files window from a different workspace')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args=parser.parse_args()
    product,bundle,launch=(SESSION['installed_launch'](*args.installed_bundle) if args.installed_bundle
                           else (ROOT,None,SESSION['launch']))
    base=Path(tempfile.mkdtemp(prefix='dock-recent-apps-',dir=ROOT/'.local/verification'))
    print(base,flush=True)
    sources = ['scripts/application_service.py', 'scripts/appearance_preferences.py', 'scripts/appearance.py',
               'shell/main.py', 'shell/Shell.qml', 'settings/Displays.qml']
    if args.restore_files_position:
        sources.extend(['files/main.py', 'crates/luma-compositor/src/window_placement.rs',
                        'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/focus.rs'])
    result=dict(passed=False, checks=[], remote=args.remote_input, restore_files_position=args.restore_files_position, sources={
        name:hashlib.sha256((product/name).read_bytes()).hexdigest() for name in sources})
    if bundle:
        result['bundle']={key:bundle[key] for key in ('name','commit','payload')}

    def record(message, **details):
        result['checks'].append(dict(message=message,**details))
        print(message,flush=True)

    refs=(Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock'))
    before=tuple(map(path_identity,refs))
    try:
        with tempfile.TemporaryDirectory(prefix='profile-',dir=base) as temporary:
            home,profile=(Path(temporary)/name for name in ('home','profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            config=profile/'config/luma'
            config.mkdir(mode=0o700)
            preferences,pin_file=(config/name for name in ('appearance.json','dock-pins.json'))
            appearance=dict(version=1,scheme='light',dock_position='right')
            if args.restore_files_position:
                appearance['dock_recent_apps']=True
            else:
                command=[ROOT/'.local/venv/bin/python',ROOT/'tests/clients/launcher_probe.py']
                for index,desktop_id in enumerate(ENTRIES,1):
                    install_fixture_entry(profile/'data', desktop_id, f'Dock History Probe {index}', command,
                                          visible=True,app_ids=(APP_ID,))
                install_fixture_entry(profile/'data', HEADLESS, 'Dock Headless Probe', [*command,'--no-window',
                                      '--exit-after-ms','500'],visible=True,app_ids=(APP_ID,))
            write_private_json(preferences,appearance)
            run=base/'session'
            with launch(run,home,profile,demo=False,remote=args.remote_input,
                        extra_args=('--profile','release')) as (process,session), ControlClient(session['runtime']) as control:
                result['compositor'] = session['compositor_build']
                if bundle:
                    binary = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                    assert binary == product/'target'/bundle['profile']/'luma-compositor'
                remote=RemoteInput(session,run,control) if args.remote_input else None
                try:
                    desk=SESSION['Desktop'](run,session,control,remote)
                    if args.restore_files_position:
                        reopen_files_placement(desk,profile,record)
                    else:
                        exercise(desk,preferences,pin_file,record)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode==0
        assert tuple(map(path_identity,refs))==before
        result['passed']=True
    except Exception as error:
        result['error']=repr(error)
        raise
    finally:
        result['verifier_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':
    main()
