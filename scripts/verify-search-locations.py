#!/usr/bin/env python3
"""Exercise real Settings controls and live scope changes in an isolated Launcher."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import runpy
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DOCUMENTS = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))
SETTINGS = 'org.luma.Settings'


def read_settings(run):
    return SESSION['read'](run/'display-settings.json').get('ui', {})


def click_launcher(desk):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    button = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'), 'Launcher geometry')
    dock = wait(lambda: next((w for w in desk.state()['windows']
                              if w.get('shell_panel') == 'dock' and w['visible'] and w['buffer']), None),
                'mapped Dock')
    desk.click(dock, button)
    wait(lambda: shell()['catalog_popup_visible'] and shell()['switcher_ui']['catalog_popup_native_focused']
         and shell()['switcher_ui']['catalog_actions']['search_focused'], 'native Launcher search focus')


def query(desk, text):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    if not shell().get('catalog_popup_visible'):
        click_launcher(desk)
    desk.send('key', 'ctrl+a', 'BackSpace')
    wait(lambda: shell()['catalog_query'] == '', 'original query cleared')
    sequence = shell()['file_search']['request']
    desk.send('type', '--clearmodifiers', '--', text)
    if text.startswith('??'):
        steps = sum(not character.isspace() for character in text)
        wait(lambda: shell()['catalog_query'] == '??' and shell()['file_search']['request'] >= sequence + steps,
             'document query delivered')
    else:
        wait(lambda: shell()['catalog_query'] == text, 'literal query delivered')


def search_view(desk, locations, expected, *, worker=True, message=''):
    def ready():
        shell = SESSION['read'](desk.run/'shell-state.json')
        state = shell.get('file_search', {})
        rows = shell.get('filtered_catalog', [])
        if (shell.get('catalog_popup_visible') and state.get('locations') == locations and not state['busy']
                and bool(state['worker_pid']) == worker and {row['name'] for row in rows} == set(expected)
                and all(row.get('file_result') for row in rows) and message in state['message']):
            return state
    return wait(ready, f'settled search with {locations} and {expected}')


def verify_worker(pid, product):
    worker = Path(f'/proc/{pid}')
    argv = (worker/'cmdline').read_bytes().split(b'\0')
    path = Path(os.fsdecode(argv[1]))
    assert path.resolve(strict=True) == product/'scripts/file_search_worker.py'
    return worker


def worker_measurement(pid, product):
    worker = verify_worker(pid, product)
    pss = next(int(line.split()[1]) for line in (worker/'smaps_rollup').read_text().splitlines()
               if line.startswith('Pss:'))
    peak = next(int(line.split()[1]) for line in (worker/'status').read_text().splitlines()
                if line.startswith('VmHWM:'))
    fields = (worker/'stat').read_bytes().rsplit(b') ', 1)[1].split()
    ticks = int(fields[11]) + int(fields[12])
    return dict(pid=pid, start_ticks=int(fields[19]), cpu_ticks=ticks, pss_kib=pss, peak_rss_kib=peak,
                cpu_seconds=round(ticks / os.sysconf('SC_CLK_TCK'), 3),
                address_space_limit_bytes=resource.prlimit(pid, resource.RLIMIT_AS)[0])


def location_page(desk):
    window = desk.window(SETTINGS)
    if window is None:
        desk.open_app('System Settings', SETTINGS)
    elif not window['active']:
        activate_window_menu(desk.control, desk.run, window['id'], desk.send)
    wait(lambda: (w := desk.window(SETTINGS)) and w['active'], 'actual Settings focus')
    desk.control_click('display-settings.json', SETTINGS, 'search_navigation')
    wait(lambda: read_settings(desk.run).get('section') == 'search', 'actual Search page')


def change(desk, path, location, expected):
    box = wait(lambda: read_settings(desk.run).get('search', {}).get(location), 'location checkbox '+location)
    desk.click(wait(lambda: desk.window(SETTINGS), 'actual Settings window'), box)
    def saved():
        try:
            current = SESSION['read'](path)
        except json.JSONDecodeError:
            # A repair can still be in flight after clicking the checkbox.
            return False
        return current.get('locations') == expected and read_settings(desk.run)['search']['locations'] == expected
    wait(saved, 'scope preference saved')


def replace_settings(path, enabled):
    temporary = path.with_suffix('.fixture')
    temporary.write_text(json.dumps(dict(version=1, locations=enabled))+'\n')
    temporary.replace(path)


def shrink_settings(desk):
    def bottom():
        frame = read_settings(desk.run).get('resizeFrame', {})
        window = desk.window(SETTINGS)
        if window and frame.get('visible') and frame['height'] == window['height']:
            handle = next(row for row in frame['handles'] if row['name'] == 'bottom')
            return window, handle
    window, handle = wait(bottom, 'actual Settings resize handle')
    offset = window['geometry_offset']
    x = round(window['x'] - offset['x'] + handle['x'] + handle['w']/2)
    y = round(window['y'] - offset['y'] + handle['y'] + handle['h']/2)
    desk.send('mousemove', x, y, 'mousedown', 1)
    try:
        time.sleep(.12)
        desk.send('mousemove', x, y - (window['height'] - 300))
        wait(lambda: read_settings(desk.run).get('window_height') == 300, 'actual minimum Settings height')
    finally:
        desk.send('mouseup', 1)


def exercise(desk, preference, record):
    run = desk.run

    def shell():
        return SESSION['read'](run/'shell-state.json')

    def close_launcher():
        desk.send('key', 'Escape')
        wait(lambda: not shell()['catalog_popup_visible'], 'Launcher closed')

    location_page(desk)
    all_locations = ['desktop', 'documents', 'downloads']
    assert not preference.exists() and read_settings(run)['search']['locations'] == all_locations
    wait(lambda: all(read_settings(run)['search'][key]['enabled'] for key in all_locations), 'three usable checkboxes')
    time.sleep(.15)
    session = desk.session
    capture(session['display'], session['xauthority'], run/'search-settings.png', session['host_window'])
    record('Settings exposes the three default locations for an existing profile without preferences')

    shrink_settings(desk)
    location_page(desk)
    view = read_settings(run)
    button = view['search_navigation']
    assert button['y'] + button['height'] <= view['window_height']
    record('the Search pane remains reachable at the minimum Settings window height')

    change(desk, preference, 'documents', ['desktop', 'downloads'])
    query(desk, '? scope')
    search_view(desk, ['desktop', 'downloads'], ['Scope Desktop.txt', 'Scope Download.txt'])
    query(desk, '?? signed scope')
    state = search_view(desk, ['desktop', 'downloads'], ['Scope Desktop.txt', 'Scope Download.txt'])
    record('turning off nested Documents in Settings excludes the subtree in name and body searches')

    original_pid = state['worker_pid']
    replace_settings(preference, ['documents'])
    state = search_view(desk, ['documents'], ['Scope Document.txt'])
    assert state['contents'] and not Path(f'/proc/{original_pid}').exists()
    record('an atomic scope update preserves the open query and can include Documents under an excluded Desktop')

    desk.send('keydown', 'Return')
    replace_settings(preference, [])
    search_view(desk, [], [], worker=False, message='System Settings')
    desk.send('keyup', 'Return')
    assert not shell()['content_open']['request']
    record('disabling all locations withdraws an open result and its held input and stops the index')

    replace_settings(preference, ['documents'])
    search_view(desk, ['documents'], ['Scope Document.txt'])
    desk.send('key', 'Return')
    wait(lambda: (state := shell()['content_open']).get('request') and state.get('ui', {}).get('open', {}).get('enabled'),
         'real search-result confirmation')
    replace_settings(preference, [])
    wait(lambda: not shell()['content_open']['request'], 'original unconfirmed selection withdrawn')
    assert desk.window(DOCUMENTS['APP']) is None
    record('withdrawing scope while Open With is pending cancels the unconfirmed search selection')

    location_page(desk)
    change(desk, preference, 'downloads', ['downloads'])
    query(desk, '?? signed scope')
    search_view(desk, ['downloads'], ['Scope Download.txt'])
    preference.write_text('invalid settings\n')
    search_view(desk, [], [], worker=False, message='could not be read')
    record('malformed on-disk preferences stop an existing query and do not broaden its scope')

    close_launcher()
    location_page(desk)
    wait(lambda: 'could not be read' in read_settings(run)['search']['message'],
         'the separate Settings process observes the malformed search preference')
    change(desk, preference, 'downloads', ['downloads'])
    query(desk, '? scope')
    search_view(desk, ['downloads'], ['Scope Download.txt'])
    record('a Settings checkbox restores the explicitly selected directory after a malformed file')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'search-locations-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    (home/'Desktop/Nested').mkdir(parents=True)
    (home/'Downloads').mkdir()
    for relative in ('Desktop/Scope Desktop.txt', 'Desktop/Nested/Scope Document.txt', 'Downloads/Scope Download.txt'):
        (home/relative).write_text('An example with signed scope in its content\n')
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Desktop/Nested"\n'
            'XDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    preference = profile/'config/file-search.json'
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-search-locations.py', 'scripts/search_locations.py', 'scripts/file_search_worker.py',
               'shell/file_search.py', 'shell/main.py', 'shell/Shell.qml', 'shell/content_open.py',
               'settings/Displays.qml', 'settings/Search.qml', 'settings/main.py', 'ui/tokens.json')
    result = dict(passed=False, remote=args.remote_input, checks=[], compositor_builds=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        for stage in ('initial', 'reopened'):
            run = base/stage
            with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input,
                                   extra_args=('--profile', args.profile)) as (proc, session):
                result['compositor_builds'].append(session['compositor_build']['sha256'])
                if stage == 'initial':
                    DOCUMENTS['install_reader'](base, profile)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        if stage == 'initial':
                            exercise(desk, preference, record)
                        else:
                            location_page(desk)
                            assert read_settings(run)['search']['locations'] == ['downloads']
                            query(desk, '?? signed scope')
                            search_view(desk, ['downloads'], ['Scope Download.txt'])
                            record('settings and Launcher use the same saved scope after a full session restart')
                    finally:
                        if remote:
                            remote.close(control)
            assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('both isolated sessions shut down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
