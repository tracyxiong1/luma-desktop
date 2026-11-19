#!/usr/bin/env python3
"""Drop real Files rows onto the Dock and confirm the bound content launch."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from PIL import Image

from application_content import FOLDER_HANDLER
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('document_validation', ROOT/'scripts/verify-document-recovery.py')
documents = importlib.util.module_from_spec(spec)
spec.loader.exec_module(documents)
application, helpers = documents.recovery, documents.helpers


def exercise(base, home, desk, record):
    run, control = desk.run, desk.control

    def shell():
        return helpers.read(run/'shell-state.json')

    def review():
        return shell().get('content_open', {})

    def launches():
        return int(desk.state()['launch_intents']['total_accepted'])

    def copied_doc():
        return next((w for w in desk.state()['windows']
                     if w['app_id'] == documents.APP and w['title'] == 'Dropped text one / Dropped text two'
                     and w['mapped'] and w['buffer']), None)

    entry = documents.install_reader(base, base/'profile')
    entry.write_text(entry.read_text().replace('NoDisplay=true', 'NoDisplay=false'))
    reader = desk.open_app('Document Reader', documents.APP, desktop_id=documents.DESKTOP)
    source = desk.open_app('Files', application.FILES)
    application.expect_tabs(run, [home], 0)
    files_id = source['id']
    original_count = launches()

    def activate_source():
        activate_window_menu(control, run, files_id, desk.send)
        return wait(lambda: next((w for w in application.windows(control, application.FILES)
                                  if w['id'] == files_id), None), 'original Files window')

    def navigate(folder):
        activate_source()
        application.navigate(desk, folder)
        application.expect_tabs(run, [folder], 0)

    def point(window, box):
        offset = window['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        return (round((window['x']-offset['x']+box['x']+box['width']/2)*scale),
                round((window['y']-offset['y']+box['y']+box['height']/2)*scale))

    def dock_button(desktop_id, *, active=False):
        ui = shell().get('switcher_ui', {})
        area = ui.get('dock_area', {})
        for row in ui.get('dock_buttons', []):
            if row['desktop_id'] != desktop_id or not row['geometry']['visible']:
                continue
            if active and not row['drop_active']:
                continue
            box = row['geometry']
            center = box['x']+box['width']/2
            if area['x'] <= center < area['x']+area['width']:
                return row

    def drag(filename, desktop_id):
        origin = activate_source()
        row = wait(lambda: next((x for x in application.files_state(run)['ui']['visibleRows']
                                 if x['name'] == filename), None), 'visible source file row')
        button = wait(lambda: dock_button(desktop_id), 'visible original Dock entry: '+desktop_id)
        dock = wait(lambda: next((w for w in desk.state()['windows']
                                  if w.get('shell_panel') == 'dock' and w['visible']), None), 'Dock surface')
        sx, sy = point(origin, row['geometry'])
        tx, ty = point(dock, button['geometry'])
        desk.send('mousemove', sx, sy, 'mousedown', 1)
        desk.send('sleep', .08, 'mousemove', sx+24, sy)
        desk.send('sleep', .10, 'mousemove', tx, ty)
        desk.send('sleep', .08, 'mousemove', tx+2, ty)
        wait(lambda: dock_button(desktop_id, active=True), 'the exact Dock target accepts the offered files')

    def visible_review(desktop_id, enabled):
        def ready():
            value = review()
            view = value.get('ui', {})
            if ((value.get('dock_drop') or {}).get('desktop_id') == desktop_id and value.get('request')
                    and view.get('request') == value['request'] and view.get('visible') and not value.get('busy')
                    and view.get('open', {}).get('enabled') is enabled):
                window = next((w for w in desk.state()['windows']
                               if w.get('shell_panel') == 'content_dialog' and w['visible'] and w['buffer']), None)
                if window:
                    return window, value
        return wait(ready, 'visible confirmation for the original Dock target')

    def close_review(window, value):
        desk.click(window, value['ui']['cancel'])
        wait(lambda: not review().get('request'), 'request closed through actual Cancel')

    folder = home/'Incoming'
    first = folder/'01-文档.txt'
    second = folder/'02-file.txt'
    navigate(folder)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(application.files_state(run)['selected_rows']) == 2, 'both source files selected')
    drag(first.name, documents.DESKTOP)
    assert not review().get('request') and launches() == original_count
    desk.send('key', 'Escape')
    wait(lambda: not dock_button(documents.DESKTOP, active=True), 'Escape clears the Dock highlighting')
    desk.send('mouseup', 1)
    assert not review().get('request') and launches() == original_count
    record('Escape while the Dock accepts the drag leaves no request or launch')

    if desk.remote:
        drag(first.name, documents.DESKTOP)
        desk.remote.close(control)
        wait(lambda: not dock_button(documents.DESKTOP, active=True), 'retiring RFB lease clears the Dock target')
        assert not review().get('request') and launches() == original_count
        desk.remote = RemoteInput(desk.session, run, control)
        record('disconnect while held withdraws the Dock offer without a review or launch')

    drag(first.name, documents.DESKTOP)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, True)
    assert launches() == original_count and copied_doc() is None
    assert [row['desktop_id'] for row in value['handlers']] == [documents.DESKTOP]
    assert value['files'].splitlines() == [str(first), str(second)]
    assert not value['ui']['defaults']['enabled']
    close_review(window, value)
    assert launches() == original_count and copied_doc() is None
    record('multi-file drop selects only the targeted application and Cancel opens nothing')

    navigate(home/'Pictures')
    drag('example.png', documents.DESKTOP)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, False)
    assert 'does not open image/png' in value['message']
    assert not value['handlers'] and launches() == original_count
    close_review(window, value)
    record('the targeted application receives clear feedback for an undeclared concrete file type')

    navigate(folder)
    drag(first.name, documents.DESKTOP)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, True)
    previous_entry = entry.read_bytes()
    fingerprint = value['dock_drop']['entry_fingerprint']
    entry.write_bytes(previous_entry.replace(b'Name=Document Reader', b'Name=Replacement Reader'))
    desk.click(window, value['ui']['open'])
    window, value = visible_review(documents.DESKTOP, False)
    assert 'application changed' in value['message'] and launches() == original_count
    assert not value['handlers'] and copied_doc() is None
    close_review(window, value)
    entry.write_bytes(previous_entry)
    dock = wait(lambda: next((w for w in desk.state()['windows']
                              if w.get('shell_panel') == 'dock' and w['visible']), None), 'Dock surface')
    launcher = shell()['switcher_ui']['buttons']['launcher']
    desk.click(dock, launcher)
    wait(lambda: shell().get('catalog_popup_visible') and any(
        row['desktop_id'] == documents.DESKTOP and row['entry_fingerprint'] == fingerprint
        for row in shell().get('application_catalog', [])), 'Launcher refreshes the original desktop entry')
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible'), 'Launcher closes normally')
    record('changing the targeted desktop entry withdraws its open action without switching to the replacement')

    navigate(folder)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(application.files_state(run)['selected_rows']) == 2, 'both source items selected again')
    drag(first.name, documents.DESKTOP)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, True)
    desk.click(window, value['ui']['open'])
    opened = wait(copied_doc, 'new managed reader opened both actual documents')
    assert opened['pid'] != reader['pid'] and launches() == original_count+1
    wait(lambda: not review().get('request'), 'Dock content review settles when reader maps')
    assert first.read_text() == 'Dropped text one' and second.read_text() == 'Dropped text two'
    record('actual Open sends both files to the bound managed reader which reads their contents')

    navigate(home/'Folders')
    initial_windows = {window['id'] for window in application.windows(control, application.FILES)}
    desk.send('key', 'ctrl+n')
    sibling = wait(lambda: next((window for window in application.windows(control, application.FILES)
                                 if window['id'] not in initial_windows), None), 'second window of the same Files instance')
    assert sibling['pid'] == source['pid']
    application.expect_tabs(run, [home/'Folders'], 0, slot=2)
    activate_source()
    reply = control.request('dock_folder_reserve', action_id='f'*32,
                            application=str(activate_source()['application']))
    assert reply['status'] == 'rejected' and reply['reason'] == 'shell_not_registered'
    record('an ordinary control peer cannot reserve a direct Files drop')

    drag('Open me', FOLDER_HANDLER)
    desk.send('key', 'Escape')
    wait(lambda: not dock_button(FOLDER_HANDLER, active=True), 'Escape clears the Files Dock offer')
    desk.send('mouseup', 1)
    assert not desk.state().get('dock_folder_drop') and not review().get('request')
    application.expect_tabs(run, [home/'Folders'], 0)
    record('Escape cancels a folder drop before changing either existing Files window')

    if desk.remote:
        drag('Open me', FOLDER_HANDLER)
        desk.remote.close(control)
        wait(lambda: not dock_button(FOLDER_HANDLER, active=True), 'retiring the RFB lease clears the Files Dock offer')
        assert not desk.state().get('dock_folder_drop') and not review().get('request')
        application.expect_tabs(run, [home/'Folders'], 0)
        desk.remote = RemoteInput(desk.session, run, control)
        record('retiring a live RFB drag cannot open a folder in the existing Files window')

    drag('Open me', FOLDER_HANDLER)
    desk.send('mouseup', 1)
    def opened_folder():
        state = desk.state()
        assert not any(window['shell_panel'] == 'content_dialog' and window['visible']
                       for window in state['windows'])
        status = state.get('dock_folder_drop') or {}
        if status.get('status') == 'opened':
            return status
    assert wait(opened_folder, 'original Files window acknowledges the physical Dock drop')['window'] == files_id
    application.expect_tabs(run, [home/'Folders', home/'Folders/Open me'], 1)
    application.expect_tabs(run, [home/'Folders'], 0, slot=2)
    assert len(application.windows(control, application.FILES)) == 2 and launches() == original_count+1
    wait(lambda: not review().get('request'), 'direct folder drop closes without a confirmation')
    record('releasing over the Files Dock entry opens a tab in the exact existing window without launching')

    application.navigate(desk, home/'Pictures')
    application.expect_tabs(run, [home/'Folders', home/'Pictures'], 1)
    previous = opened_folder()
    drag('example.png', FOLDER_HANDLER)
    desk.send('mouseup', 1)
    window, value = visible_review(FOLDER_HANDLER, False)
    assert 'does not open image/png' in value['message'] and not value['handlers']
    assert desk.state()['dock_folder_drop']['action_id'] != previous['action_id']
    close_review(window, value)
    application.expect_tabs(run, [home/'Folders', home/'Pictures'], 1)
    assert launches() == original_count+1
    record('dropping an unsupported file into the existing Files target reports the type without opening a tab')


def check_folder_identity(home, record):
    from application_content import FIELDS, current_identity

    folder = home/'Replaceable folder'
    folder.mkdir()
    identity = dict(zip(FIELDS, current_identity(folder.stat())))
    intent = dict(version=2, sources=[dict(uri=folder.as_uri(), identity=identity, target_identity=identity)])
    command = [sys.executable, str(ROOT/'scripts/content_open_worker.py'), '--validate-folder']

    def validate():
        result = subprocess.run(command, input=json.dumps(intent)+'\n', capture_output=True,
                                text=True, check=True, timeout=5)
        return json.loads(result.stdout)

    assert validate()['path'] == str(folder)
    folder.rename(home/'Previous folder')
    folder.mkdir()
    result = validate()
    assert result['status'] == 'error' and 'changed' in result['message']
    record('the receiving Files worker rejects a replacement directory with the same path')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'dock-file-drop-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    (home/'Incoming').mkdir()
    (home/'Incoming/01-文档.txt').write_text('Dropped text one')
    (home/'Incoming/02-file.txt').write_text('Dropped text two')
    (home/'Folders/Open me').mkdir(parents=True)
    (home/'Pictures').mkdir()
    Image.new('RGB',(16,16),'blue').save(home/'Pictures/example.png')
    paths = ('shell/Shell.qml','shell/ContentOpenWindow.qml','shell/content_open.py','scripts/application_model.py',
             'files/folder_drop.py','files/window_placement_client.c','protocols/luma-folder-open-v1.xml','scripts/build.sh',
             'scripts/content_open_worker.py','scripts/content_handlers.py','scripts/desktop_catalog.py',
             'scripts/verify-document-recovery.py',str(Path(__file__).relative_to(ROOT)))
    sources = application.sources() | {path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths}
    result = dict(passed=False,checks=[],source_sha256=sources,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name):
        result['checks'].append(dict(name=name,passed=True))
        print(name,flush=True)

    references = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        check_folder_identity(home, record)
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    exercise(base, home, desk, record)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        record('isolated session stops and leaves the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(base,flush=True)


if __name__=='__main__':
    main()
