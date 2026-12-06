#!/usr/bin/env python3
"""Verify Files browsing before and after resizing to a short work area."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
FILES = 'org.luma.Files'


def exercise(desk, home, result, record):
    def state():
        return SESSION['read'](desk.run/'files-state.json')

    def ui():
        return state().get('ui', {})

    def shot(name):
        session = desk.session
        capture(session['display'], session['xauthority'], desk.run/name, session['host_window'])

    original = desk.open_app('Files', FILES)

    def resize(width, height, *, compact):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)

        def ready():
            snapshot = desk.state()
            output = snapshot['outputs'][0]
            window = next((row for row in snapshot['windows'] if row['id'] == original['id']), None)
            if ((output['width'], output['height']) != (width, height)
                    or not window or not window['active'] or not window['buffer'] or window['layout_pending']
                    or ui().get('shortBrowser') is not compact):
                return None
            area = output['work_area']
            size = window['width'], window['height']
            if compact and size != (area['width'], area['height']):
                return None
            if size != (window['buffer']['width'], window['buffer']['height']):
                return None
            return dict(work_area=area, width=window['width'], height=window['height'],
                        buffer=window['buffer'], id=window['id'], pid=window['pid'])

        key = f'{width}x{height}'
        result[key] = wait(ready, f'the original Files presents an unscaled {key} layout')
        assert result[key]['pid'] == original['pid']

    def contained(box, area):
        return all(area[axis] <= box[axis] < box[axis] + box[extent] <= area[axis] + area[extent]
                   for axis, extent in (('x', 'width'), ('y', 'height')))

    def check_toolbar(key):
        client = dict(result[key], x=0, y=0)
        controls = ('address', 'up', 'compactPlacesButton', 'compactActionsButton', 'listing')

        def ready():
            view = ui()
            result[key]['controls'] = {control: view.get(control) for control in controls}
            return (view.get('shortBrowser') and all(view.get(control) and contained(view[control], client)
                                                   for control in controls)
                    and view['listing']['height'] >= view['rowHeight'])

        wait(ready, f'the Files toolbar and a complete row fit {key} after the Qt layout is drawn')

    def go(folder):
        return wait(lambda: state().get('path') == str(folder) and not state().get('busy'),
                    f'Files finishes opening {folder.name}')

    def click(control):
        geometry = wait(lambda: ui().get(control), f'actual {control} geometry')
        desk.click(desk.window(FILES), geometry)

    def focused_action(name):
        entry = next((item for item in ui().get('compactActions', ()) if item['name'] == name), None)
        return entry and entry['geometry']['focused'] and entry['inView']

    def reach_action(name):
        for _ in range(30):
            if focused_action(name):
                return
            before = ui()['compactActionsIndex']
            desk.send('key', 'Down')
            wait(lambda: ui()['compactActionsIndex'] != before, 'the Actions highlight moves')
        assert focused_action(name), name

    go(home)
    resize(320, 360, compact=True)
    check_toolbar('320x360')
    desk.send('key', 'ctrl+t')
    wait(lambda: len(state().get('tabs', ())) == 2 and ui().get('tabPicker'), 'the short toolbar exposes both tabs')
    desk.send('key', 'ctrl+l')
    wait(lambda: ui()['address']['focused'], 'the actual folder address is focused')
    target = home/'A-first'
    desk.send('type', '--clearmodifiers', '--', str(target))
    wait(lambda: ui().get('addressText') == str(target), 'the real address editor contains an unsubmitted path')
    resize(320, 240, compact=True)
    check_toolbar('320x240')
    assert ui()['address']['focused'] and ui()['addressText'] == str(target)
    desk.send('key', 'Return')
    go(target)
    wait(lambda: ui().get('listingFocused'), 'the file list regains focus after submitting the address')
    shot('short-files.png')
    record('the Files buffer fits both short work areas and the address draft survives resizing')

    click('tabPicker')
    wait(lambda: ui().get('tabMenuOpened') and len(ui()['tabChoices']) == 2, 'the short tab picker shows both folders')
    desk.send('key', 'Home', 'Return')
    go(home)
    wait(lambda: ui().get('listingFocused'), 'the folder tab picker returns to its file list')
    desk.send('key', 'End')
    row = wait(lambda: next((entry['geometry'] for entry in ui().get('visibleRows', ())
                            if entry['name'] == 'B-second' and contained(entry['geometry'], ui()['listing'])), None),
               'the final folder row is wholly visible on the short output')
    desk.click(desk.window(FILES), row)
    desk.send('key', 'Return')
    go(home/'B-second')
    record('the short tab picker, keyboard scrolling and a real file row navigate in the original window')

    resize(320, 360, compact=True)
    click('compactActionsButton')
    wait(lambda: ui().get('compactActionsOpen'), 'the Actions menu is available on the short toolbar')
    desk.send('key', 'Home', 'Return')
    wait(lambda: ui().get('operationVisible') and ui().get('operationKind') == 'mkdir',
         'keyboard selection in the compact Actions menu opens New Folder')
    wait(lambda: ui().get('destination', {}).get('focused'), 'the actual folder name field is focused')
    desk.send('type', '--clearmodifiers', '--', 'Short Folder')
    wait(lambda: ui().get('destinationText') == 'Short Folder', 'the real dialog holds the pending folder name')
    resize(320, 240, compact=True)
    client = dict(x=0, y=0, width=320, height=92)

    def operation_fits():
        view = ui()
        frame = view.get('operationFrame')
        return (frame and contained(frame, client) and view['destination']['focused']
                and view['destinationText'] == 'Short Folder'
                and all(contained(view[key], frame) for key in ('destination', 'operationAccept', 'operationCancel')))

    wait(operation_fits, 'the edited name and both file operation buttons fit the short output without scaling')
    shot('short-operation.png')
    click('operationAccept')
    wait(lambda: (home/'B-second/Short Folder').is_dir() and not ui().get('operationVisible'),
         'clicking the real Create button writes the folder')
    record('New Folder preserves its draft and focus when shortened, then creates the folder through the visible button')

    desk.send('key', 'ctrl+l', 'Return')
    wait(lambda: ui().get('listingFocused'), 'the original file list is ready for another operation')
    desk.send('key', 'Home', 'F2')
    wait(lambda: ui().get('operationKind') == 'rename' and ui().get('destination', {}).get('focused')
         and 'Short Folder' in ui().get('operationHeading', ''), 'short Rename identifies the original folder')
    desk.send('type', '--clearmodifiers', '--', 'Renamed Folder')
    wait(lambda: ui().get('destinationText') == 'Renamed Folder', 'the new folder name reaches the actual editor')
    click('operationAccept')
    wait(lambda: (home/'B-second/Renamed Folder').is_dir() and not (home/'B-second/Short Folder').exists()
         and not ui().get('operationVisible'), 'short Rename changes the original folder on disk')
    record('the short Rename heading identifies the original folder and the visible confirmation renames it')

    click('compactActionsButton')
    wait(lambda: ui().get('compactActionsOpen'), 'the short Actions menu reopens')
    reach_action('shortQueue')
    desk.send('key', 'Return')
    wait(lambda: ui().get('queueVisible'), 'the file Queue opens from the short Actions menu')
    wait(lambda: (frame := ui().get('queueFrame')) and contained(frame, client)
         and contained(ui()['queueClose'], frame), 'Queue and its Close button fit the short output at original scale')
    desk.send('key', 'Escape')
    wait(lambda: not ui().get('queueVisible'), 'Escape returns from the file Queue')
    resize(320, 240, compact=True)
    assert len(state()['tabs']) == 2
    record('Queue stays accessible and closing it restores the unscaled short browser')

    desk.send('key', 'ctrl+l', 'Return', 'Home')
    wait(lambda: ui().get('listingFocused') and state().get('selected_rows') == [0], 'the renamed folder is selected for Copy')
    click('compactActionsButton')
    wait(lambda: ui().get('compactActionsOpen'), 'the short Actions menu opens for the selected folder')
    reach_action('shortQueue')
    desk.send('key', 'End')
    wait(lambda: focused_action('newWindowTask'), 'End from the short Queue row reaches the final Actions item')
    view = ui()
    result['short_actions_end'] = dict(viewport=view['compactActionsViewport'],
                                      item=next(item['geometry'] for item in view['compactActions']
                                                if item['name'] == 'newWindowTask'))
    desk.send('key', 'Home')
    wait(lambda: focused_action('newFolderTask'), 'Home returns to the first available Actions item')
    reach_action('copyTask')
    desk.send('key', 'Return')
    wait(lambda: ui().get('operationVisible') and ui().get('operationKind') == 'copy',
         'the Copy dialog opens after traversing the short-only menu rows')
    record('short Actions traversal reaches Copy and both ends of the menu without getting stuck on Queue')

    target = home/'A-target/Existing Folder'
    wait(lambda: ui().get('destination', {}).get('focused'), 'the actual Copy destination is focused')
    desk.send('type', '--clearmodifiers', '--', str(target))
    wait(lambda: ui().get('destinationText') == str(target), 'Copy has a real existing destination')
    click('operationAccept')
    wait(lambda: ui().get('conflictOpened') and ui().get('conflictViewport', {}).get('focused'),
         'the short conflict opens with its details ready to scroll')
    resize(320, 240, compact=True)
    assert contained(ui()['conflictFrame'], client)
    desk.send('key', 'Page_Down')
    wait(lambda: ui().get('conflictScrollOffset', 0) > 0, 'the real keyboard scrolls the conflict details')

    actions = ('conflictViewport', 'keepBoth', 'replaceTask', 'skipTask', 'cancelConflict', 'closeConflict')

    def focus_conflict_action(key):
        def focus_state():
            view = ui()
            return tuple(view.get(action, {}).get('focused') for action in actions)

        for _ in actions:
            if ui()[key]['focused']:
                break
            before = focus_state()
            desk.send('key', 'Tab')
            wait(lambda: focus_state() != before, 'Tab changes focus inside the short conflict')
        wait(lambda: (view := ui())[key]['focused'] and contained(view[key], view['conflictViewport']),
             f'{key} is focused and completely visible in the short conflict')

    focus_conflict_action('closeConflict')
    resize(960, 720, compact=False)
    assert ui()['conflictOpened'] and ui()['closeConflict']['focused']
    resize(320, 240, compact=True)
    wait(lambda: ui()['conflictOpened'] and ui()['closeConflict']['focused']
         and contained(ui()['closeConflict'], ui()['conflictViewport']),
         'the focused conflict action is still visible after shrinking the original window again')
    shot('short-conflict.png')
    click('closeConflict')
    wait(lambda: (view := ui()).get('closeTaskVisible') and contained(view['closeTaskFrame'], client)
         and all(contained(view[key], view['closeTaskFrame']) for key in ('closeTaskYes', 'closeTaskNo')),
         'both close confirmation buttons fit within the original unscaled client')
    click('closeTaskNo')
    wait(lambda: not ui().get('closeTaskVisible') and ui().get('conflictOpened'),
         'declining Close Files returns to the original conflict')
    focus_conflict_action('cancelConflict')
    click('cancelConflict')
    wait(lambda: not ui().get('conflictVisible') and not state().get('task_busy'),
         'the visible Cancel button stops the task')
    assert (target/'marker.txt').read_text() == 'keep this destination'
    assert (home/'B-second/Renamed Folder').is_dir()
    record('short conflict actions scroll into view, and declining Close Files then cancelling preserves both folders')

    resize(960, 720, compact=False)
    go(home/'B-second')
    assert len(state()['tabs']) == 2
    record('widening restores the regular Files layout with both original tabs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-short-output-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    for name in ('A-first/Inside', 'B-second'):
        (home/name).mkdir(parents=True, mode=0o700)
    target = home/'A-target/Existing Folder'
    target.mkdir(parents=True, mode=0o700)
    (target/'marker.txt').write_text('keep this destination')
    SessionProfile(profile).close()
    product, bundle, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote=args.remote_input, bundle=bundle, checks=[], layout={},
                  files_qml_sha256=hashlib.sha256((product/'files/Files.qml').read_bytes()).hexdigest())
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        options = ('--profile', bundle['profile']) if bundle else ()
        with launch(run, home, profile, remote=args.remote_input, demo=False, extra_args=options) as (_, session):
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, client)
                    exercise(desk, home, result['layout'], record)
                finally:
                    if client:
                        client.close(control)
        assert [path_identity(path) for path in references] == before
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
