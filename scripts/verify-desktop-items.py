#!/usr/bin/env python3
"""Exercise native and authenticated-RFB desktop items through actual input."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_content import FOLDER_HANDLER
from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('wallpaper_validation', ROOT/'scripts/verify-wallpaper.py')
wallpaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wallpaper)
helpers = wallpaper.helpers
workspace = wallpaper.workspace
document_spec = importlib.util.spec_from_file_location('document_validation', ROOT/'scripts/verify-document-recovery.py')
documents = importlib.util.module_from_spec(document_spec)
document_spec.loader.exec_module(documents)


def shell(desk):
    return helpers.read(desk.run/'shell-state.json')


def panel(desk, kind):
    return next((window for window in desk.state()['windows'] if window['shell_panel'] == kind
                 and window['visible'] and window['buffer']), None)


def row(desk, name):
    return next((row for row in shell(desk).get('desktop_items_ui', {}).get('rows', [])
                 if row['name'] == name), None)


def click_item(desk, name, repeat=2):
    surface = wait(lambda: panel(desk, 'desktop_items'), 'mapped desktop items')
    box = wait(lambda: row(desk, name), 'visible desktop item '+name)
    desk.click(surface, box)
    if repeat == 2:
        time.sleep(.08)
        desk.send('click', 1)


def toggled(desk, enabled):
    wallpaper.settings_page(desk)
    button = wait(lambda: wallpaper.ui(desk).get('wallpaper', {}).get('desktop_items'),
                  'actual desktop items checkbox')
    assert wallpaper.ui(desk)['wallpaper']['items_shown'] != enabled
    desk.click(desk.window(wallpaper.SETTINGS), button)
    wait(lambda: wallpaper.ui(desk)['wallpaper']['items_shown'] == enabled, 'checkbox change saved')


def presented_chooser(desk):
    return next((w for w in desk.state()['windows'] if w['title'] == 'Luma Desktop Open With'
                 and w['visible'] and w['buffer']), None)


def chooser(desk, path, handler):
    def ready():
        state = shell(desk).get('content_open', {})
        control = state.get('ui', {})
        index = state.get('selected', -1)
        if (str(path) in state.get('files', '') and not state.get('busy', True)
                and control.get('request') == state.get('request') and control.get('open', {}).get('enabled')
                and index >= 0 and state['handlers'][index]['desktop_id'] == handler):
            return state
    state = wait(ready, 'real desktop chooser pins '+path.name, 10)
    window = wait(lambda: presented_chooser(desk), 'rendered desktop chooser')
    return window, state['ui']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'desktop-items-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    directory = home/'LumaDesk'
    folder = directory/'01 Folder'
    folder.mkdir(parents=True)
    (folder/'Inside.txt').write_text('inside the original folder', encoding='utf-8')
    document = directory/'02 中文 <test>.txt'
    document.write_text('desktop test original text', encoding='utf-8')
    (directory/'.hidden').touch()
    (directory/'broken').symlink_to('absent')
    os.mkfifo(directory/'pipe')
    (home/'Home-only.txt').touch()
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    (config/'user-dirs.dirs').write_text('XDG_DESKTOP_DIR="$HOME/LumaDesk"\n')
    lease.close()
    pref = config/'show-desktop-items'
    sources = workspace.sources()
    paths = list((ROOT/'shell').glob('*.py')) + list((ROOT/'shell').glob('*.qml'))
    paths += [ROOT/'scripts'/name for name in ('application_content.py', 'application_model.py',
              'application_service.py', 'content_open_worker.py', 'desktop_preferences.py',
              'desktop_items_scan.py', 'document_recovery.py', 'verify-wallpaper.py',
              'verify-document-recovery.py', 'verify-desktop-items.py', 'capture.py')]
    paths += [ROOT/'files/scan.py', ROOT/'files/main.py', ROOT/'settings/Wallpaper.qml', ROOT/'settings/main.py']
    sources.update({str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
    result = dict(passed=False, remote=args.remote_input, checks=[], core_builds=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        run = base/'primary'
        with helpers.launch(run, home, profile, remote=args.remote_input, extra_args=('--profile', args.profile)) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            documents.install_reader(base, profile, 'wayland')
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    assert panel(desk, 'desktop_items') is None
                    toggled(desk, True)
                    wallpaper.key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'Show Desktop from keyboard')
                    wait(lambda: panel(desk, 'desktop_items'), 'real desktop items surface')
                    rows = wait(lambda: shell(desk).get('desktop_items_ui', {}).get('rows') if row(desk, document.name)
                                and row(desk, folder.name) else None, 'both real desktop entries')
                    assert {item['name'] for item in rows} == {folder.name, document.name}
                    assert pref.read_text() == '1\n'
                    capture(session['display'], session['xauthority'], run/'desktop-items.png', session['host_window'])
                    record('the actual checkbox displays the configured folder items on Show Desktop')

                    click_item(desk, document.name)
                    dialog, ui = chooser(desk, document, documents.DESKTOP)
                    assert workspace.model(desk)['desktop_shown']
                    assert desk.window(documents.APP) is None
                    desk.click(dialog, ui['cancel'])
                    wait(lambda: not presented_chooser(desk), 'real Cancel closes the desktop chooser')
                    assert desk.window(documents.APP) is None
                    record('real desktop double click previews the exact file and Cancel leaves it unopened')

                    click_item(desk, document.name)
                    dialog, ui = chooser(desk, document, documents.DESKTOP)
                    desk.click(dialog, ui['open'])
                    reader = wait(lambda: desk.window(documents.APP), 'document reader receives selected file')
                    assert reader['title'] == document.read_text()
                    assert not workspace.model(desk)['desktop_shown']
                    wait(lambda: not presented_chooser(desk) and (w := desk.window(documents.APP))
                         and w['active'], 'document owns focus after confirmation closes')
                    record('real Open executes the managed document handler and reveals the new document')

                    wallpaper.key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'desktop code hides document window')
                    click_item(desk, folder.name)
                    dialog, ui = chooser(desk, folder, FOLDER_HANDLER)
                    displaced = directory/'Saved original folder'
                    folder.rename(displaced)
                    folder.mkdir()
                    desk.click(dialog, ui['open'])
                    wait(lambda: 'changed' in shell(desk).get('content_open', {}).get('message', ''),
                         'the accepted operation refuses the replacement directory')
                    assert desk.window('org.luma.Files') is None
                    desk.click(dialog, ui['cancel'])
                    wait(lambda: not presented_chooser(desk), 'cancel the stale folder choice')
                    wait(lambda: row(desk, displaced.name), 'desktop has published the intermediate rename')
                    folder.rmdir()
                    displaced.rename(folder)
                    wait(lambda: row(desk, folder.name) and not row(desk, displaced.name),
                         'the original directory is restored in the real item grid')
                    if not workspace.model(desk)['desktop_shown']:
                        wallpaper.key(desk, 'd')
                        wait(lambda: workspace.model(desk)['desktop_shown'], 'desktop shown for the restored folder')
                    record('replacing a directory after confirmation is prepared cannot open the replacement')

                    click_item(desk, folder.name)
                    dialog, ui = chooser(desk, folder, FOLDER_HANDLER)
                    desk.click(dialog, ui['open'])
                    opened = wait(lambda: desk.window('org.luma.Files'), 'managed Files opens actual folder')
                    state = wait(lambda: data if (data := helpers.read(run/'files-state.json')).get('path') == str(folder)
                                 and not data.get('busy', True) else None, 'real Files on the selected directory')
                    assert any(item['name'] == 'Inside.txt' for item in state['rows'])
                    assert opened['pid'] != reader['pid']
                    record('real folder selection opens Files at the exact directory')

                    wait(lambda: not presented_chooser(desk), 'folder confirmation closes')
                    activate_window_menu(control, run, opened['id'], desk.send, operation='maximize')
                    wait(lambda: (window := desk.window('org.luma.Files')) and window['maximized']
                         and not window['layout_pending'], 'Files covers the desktop icon position')
                    click_item(desk, folder.name)
                    time.sleep(.3)
                    assert not presented_chooser(desk) and desk.window('org.luma.Files')['active']
                    record('double click over a covered icon goes to the ordinary foreground window')

                    activate_window_menu(control, run, opened['id'], desk.send, operation='fullscreen')
                    items = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'desktop_items')
                    wait(lambda: opened['id'] in (shown := control.request('metrics')['presented_windows'])
                         and items['id'] not in shown, 'fullscreen omits desktop item pixels')
                    activate_window_menu(control, run, opened['id'], desk.send, operation='unfullscreen')
                    record('fullscreen removes desktop items from the frame')

                    renamed = directory/'03 renamed.txt'
                    document.rename(renamed)
                    wait(lambda: row(desk, renamed.name) and not row(desk, document.name),
                         'a real directory change refreshes the displayed entries')
                    record('renaming a file refreshes the real desktop listing')
                finally:
                    if client:
                        client.close(control)

        second = base/'reopened'
        with helpers.launch(second, home, profile, remote=not args.remote_input, demo=False,
                            extra_args=('--profile', args.profile)) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, second, control) if not args.remote_input else None
                try:
                    desk = helpers.Desktop(second, session, control, client)
                    wait(lambda: row(desk, renamed.name), 'saved enable shows actual items after restart')
                    toggled(desk, False)
                    wait(lambda: not panel(desk, 'desktop_items'), 'real checkbox withdraws desktop item surface')
                    assert (folder/'Inside.txt').is_file() and renamed.is_file() and pref.read_text() == '0\n'
                    record('saved visibility survives session reopen and the real checkbox withdraws items live')
                finally:
                    if client:
                        client.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
