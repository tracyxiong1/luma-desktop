#!/usr/bin/env python3
"""Exercise Notes on the actual 184-pixel work area beside a Large Dock."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from PIL import Image

from appearance_preferences import Preferences, palette_colors
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']


def exercise(desk, result, record, directory, accent):
    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)

        def available():
            state = desk.state()
            output = state['outputs'][0]
            area = output['work_area']
            if (output['width'], output['height']) == (width,height) and area['width'] == width-136:
                return area
            return None

        return wait(available, 'the actual side Dock work area follows the private output')

    def present(window_id):
        return next((w for w in desk.state()['windows'] if w['id'] == window_id and w['mapped'] and w['buffer']), None)

    def shot(name):
        capture(desk.session['display'], desk.session['xauthority'], directory/name, desk.session['host_window'])

    def edit(text):
        desk.send('type', '--clearmodifiers', '--', text)

    def geometry(window, name, *, title_bar=False):
        slot = 1 if window['id'] == first['id'] else 2
        state = NOTES['diagnostic'](desk.run, window, slot)[1].get('chrome', {})
        return (state.get('chrome', {}) if title_bar else state).get(name)

    def contained(box, width, height):
        return (box and 0 <= box['x'] < box['x'] + box['width'] <= width
                and 0 <= box['y'] < box['y'] + box['height'] <= height)

    def click(window, name, *, title_bar=False):
        box = wait(lambda: geometry(window,name,title_bar=title_bar), 'Notes presents '+name)
        assert contained(box,window['width'],window['height']), (name,box,window)
        desk.click(window,box)
        return box

    def resize_window_height(window, height):
        frame = wait(lambda: geometry(window, 'resizeFrame'), 'Notes publishes its resize handles')
        bottom = next(handle for handle in frame['handles'] if handle['name'] == 'bottom')
        x = window['x'] + bottom['x'] + bottom['w'] // 2
        y = window['y'] + bottom['y'] + bottom['h'] // 2
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            for step in (1, 2, 3):
                desk.send('sleep', .05, 'mousemove', x, y + round((height-window['height'])*step/3))
        finally:
            desk.send('mouseup', 1)
        return wait(lambda: fits(window['id'], narrow, f'height_{height}', (184, height)),
                    f'the original Notes reaches {height} logical pixels')

    def fits(window_id, area, label, expected):
        window = present(window_id)
        if not window:
            return None
        result[label] = {key: window[key] for key in ('id','pid','x','y','width','height','buffer')}
        return window if (
            (window['width'],window['height']) == expected
            and (window['buffer']['width'],window['buffer']['height']) == expected
            and area['x'] <= window['x'] <= area['x']+area['width']-window['width']
            and area['y'] <= window['y'] <= area['y']+area['height']-window['height']
            and window['id'] in desk.control.request('metrics')['presented_windows']
        ) else None

    def large_output():
        state = desk.state()
        return state['outputs'][0] if state['dock_size'] == 'large' and state['dock_position'] != 'bottom' else None

    initial = desk.state()['outputs'][0] if result['default_desktop'] else wait(
        large_output, 'the Large side Dock is applied')
    wide = initial['work_area']
    first = desk.open_app('Luma Notes',NOTES['APP'],desktop_id=NOTES['DESKTOP'])
    first = wait(lambda: fits(first['id'],wide,'wide',(600,400)), 'the original Notes buffer is presented')
    wait(lambda: NOTES['diagnostic'](desk.run,first)[1].get('focused'), 'the original Notes editor is focused')
    if result['default_desktop']:
        wait(lambda: geometry(first, 'materialActive', title_bar=True), 'fresh profile enables title-bar blur')
        desk.send('mousemove', 40, 80, 'sleep', .4)
    shot('notes-wide.png')
    if not result['high_contrast']:
        with Image.open(directory/'notes-wide.png') as frame:
            x, y = first['x'] + 180, first['y'] + 44
            seam = [frame.getpixel((x, y + dy)) for dy in (-1, 0, 1, 8)]
            assert all(max(channel) - min(channel) <= 2 for channel in zip(*seam)), seam
        record('the document title bar meets the paper without a separator')
    if result['default_desktop']:
        record('new profile opens a floating document with a live glass title bar')
        return
    edit('Original text')
    NOTES['note_state'](desk.run,first,'Original text',dirty=True)
    saved = directory/'home/A.txt'
    desk.send('key','ctrl+s')
    NOTES['save_dialog'](desk,saved)
    NOTES['note_state'](desk.run,first,'Original text',name='A.txt')
    assert saved.read_text() == 'Original text'
    narrow = result['work_area'] = resize(320,240)
    try:
        resized = wait(lambda: fits(first['id'],narrow,'compact',(184,212)), 'Notes draws a buffer equal to the narrow work area')
    except AssertionError:
        shot('notes-compact.png')
        raise
    assert resized['pid'] == first['pid']
    editor = wait(lambda: box if contained(box:=geometry(resized,'noteEditor'),184,212)
                  and box['width'] >= 160 and box['height'] >= 100 else None, 'the native editor stays visible')
    result['editor'] = editor
    assert geometry(resized,'captionWidth',title_bar=True) >= 70
    if 'bundle' not in result:
        find = geometry(resized, 'compactFind')
        actions = geometry(resized, 'compactActions')
        assert editor['height'] >= 140 and editor['width'] >= 180, editor
        assert all(contained(box, 184, 44) for box in (find, actions)), (find, actions)
        assert find['x'] + find['width'] <= actions['x'], (find, actions)
        assert geometry(resized, 'displayCaption', title_bar=True) == saved.name
        offset = resized['geometry_offset']
        desk.send('mousemove', round(resized['x'] - offset['x'] + 92),
                  round(resized['y'] - offset['y'] + 53), 'click', 3)
        wait(lambda: geometry(resized, 'menuOpened', title_bar=True), 'right click on the file name opens window actions')
        desk.send('key', 'Escape')
        wait(lambda: not geometry(resized, 'menuOpened', title_bar=True), 'dismiss title actions')
        record('the filename row opens window actions and leaves 140 pixels or more for editing')
    desk.click(resized,editor)
    desk.send('key','ctrl+End')
    edit(' remains editable')
    original_text = 'Original text remains editable'
    NOTES['note_state'](desk.run,first,original_text,dirty=True)
    shot('notes-compact.png')
    record('the original Notes window renders without downscaling and continues editing')

    def focused_window_action(label, window=None, *, slot=1):
        chrome = NOTES['diagnostic'](desk.run, window or resized, slot)[1].get('chrome', {}).get('chrome', {})
        return chrome if (chrome.get('menuOpened') and chrome.get('menuSelection') == label
                          and chrome.get('menuSelectionFocused')) else None

    desk.send('key','alt+space')
    menu = wait(lambda: focused_window_action('Fill work area'), 'the first enabled compact window action receives focus')
    result['keyboard_window_menu'] = menu['menuSelectionRect']
    assert contained(menu['menuSelectionRect'],184,212), menu
    def painted_selection(selection, label, name):
        box = selection['menuSelectionRect']
        offset = resized['geometry_offset']
        position = (round(resized['x'] - offset['x'] + box['x'] + box['width'] - 8),
                    round(resized['y'] - offset['y'] + box['y'] + box['height']/2))

        def presented():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            return frame if frame.getpixel(position) == accent else None

        frame = wait(presented, f'the presented {label} row has the active accent')
        frame.save(directory/name)
        return position

    painted_selection(menu, 'Fill work area', 'notes-compact-window-menu.png')
    desk.send('key','Down')
    center = wait(lambda: focused_window_action('Center'), 'Center follows Fill in the compact menu')
    assert contained(center['menuSelectionRect'], 184, 212), center
    desk.send('key','Down')
    next_action = wait(lambda: focused_window_action('Enter fullscreen'), 'the next compact window action receives focus')
    assert contained(next_action['menuSelectionRect'],184,212), next_action
    desk.send('key','Up')
    wait(lambda: focused_window_action('Center'), 'Up returns to Center')
    desk.send('key','Up')
    wait(lambda: focused_window_action('Fill work area'), 'the compact keyboard selection returns to the first row')
    box = next_action['menuSelectionRect']
    offset = resized['geometry_offset']
    desk.send('mousemove', round(resized['x']-offset['x']+box['x']+box['width']/2),
              round(resized['y']-offset['y']+box['y']+box['height']/2))
    wait(lambda: focused_window_action('Enter fullscreen'), 'a real mouse move takes over the menu selection', 4)
    desk.send('key','Escape')
    wait(lambda: not geometry(resized,'menuOpened',title_bar=True)
         and NOTES['diagnostic'](desk.run,first)[1].get('focused'), 'Escape returns to the compact Notes editor')
    edit('!')
    NOTES['note_state'](desk.run,first,original_text+'!',dirty=True)
    desk.send('key','BackSpace')
    NOTES['note_state'](desk.run,first,original_text,dirty=True)
    record('the keyboard window menu fits and keeps both focused actions and the original editor reachable')

    click(resized,'close',title_bar=True)
    cancel = click(resized,'cancelDiscard')
    result['discard_cancel'] = cancel
    wait(lambda: not geometry(resized,'cancelDiscard'), 'Cancel leaves the original Notes window open')
    NOTES['note_state'](desk.run,first,original_text,dirty=True)
    record('the native title-bar close and confirmation Cancel preserve the draft')

    click(resized,'compactActions')
    result['save_menu_item'] = click(resized,'compactSave')
    NOTES['note_state'](desk.run,first,original_text,name='A.txt')
    assert saved.read_text() == original_text
    record('Save in the compact menu writes the original document')

    click(resized,'compactActions')
    wait(lambda: geometry(resized,'compactNewWindow'), 'the real compact menu is presented')
    if 'bundle' not in result:
        # The popup starts without a selection on pointer opening.
        desk.send('key', 'Down', 'Down', 'Down')
        save = geometry(resized, 'compactSave')
        x, y = painted_selection({'menuSelectionRect': save}, 'Save', 'notes-compact-save.png')
        with Image.open(directory/'notes-compact-save.png') as frame:
            left = round(x - save['width'] + 8)
            icon = frame.crop((left+9, y-8, left+25, y+8)).convert('L')
            hist = icon.histogram()
            contrasting = sum(hist[:100]) if result['scheme'] == 'dark' else sum(hist[210:])
            assert contrasting >= 12, 'selected Save symbol lacks contrast'
        desk.send('key', 'Escape')
        wait(lambda: not geometry(resized, 'compactNewWindow'), 'Escape dismisses note actions')
        click(resized,'compactActions')
        wait(lambda: geometry(resized,'compactNewWindow'), 'the action menu reopens without a command')
        record('arrow keys select Save with a contrasting glyph and Escape dismisses the action menu')
    shot('notes-compact-actions.png')
    result['new_window_menu_item'] = click(resized,'compactNewWindow')
    second = wait(lambda: next((w for w in desk.state()['windows'] if w['app_id'] == NOTES['APP']
                                and w['pid'] == first['pid'] and w['id'] != first['id']
                                and w['active'] and w['buffer']), None), 'New Window maps a separate second Notes window')
    second = wait(lambda: fits(second['id'],narrow,'new_window',(184,212)), 'the new window fits on its first output')
    NOTES['note_state'](desk.run,second,'',slot=2)
    assert saved.read_text() == original_text

    edit('Second draft')
    second_draft = 'Second draft'

    def select_minimize():
        # Keep the pointer outside the opening popup during keyboard navigation.
        desk.send('mousemove', 2, 2)
        desk.send('key', 'alt+space')
        wait(lambda: focused_window_action('Fill work area', second, slot=2), 'the second window opens its own menu')
        desk.send('key', 'End')
        wait(lambda: focused_window_action('Close', second, slot=2), 'End focuses Close on the second window')
        desk.send('key', 'Up')
        wait(lambda: focused_window_action('Minimize', second, slot=2), 'Up focuses Minimize on the second window')

    select_minimize()
    desk.send('keydown', 'Return')
    try:
        desk.send('key', 'End')
        wait(lambda: focused_window_action('Close', second, slot=2), 'End moves focus during an older confirmation')
    finally:
        desk.send('keyup', 'Return')
    desk.send('key', 'Home')
    wait(lambda: focused_window_action('Fill work area', second, slot=2),
         'the same menu stays open after release of the older confirmation')
    assert present(second['id'])['active'] and not present(second['id'])['minimized']
    desk.send('key', 'Escape')
    wait(lambda: NOTES['diagnostic'](desk.run, second, 2)[1].get('focused'),
         'cancel returns to the second editor')
    NOTES['note_state'](desk.run, second, second_draft, dirty=True, slot=2)
    record('moving from Minimize to Close cancels an already held Return')

    restores = []
    for attempt in range(2):
        NOTES['note_state'](desk.run, second, second_draft, dirty=True, slot=2)
        select_minimize()
        desk.send('key', 'Return')
        hidden = wait(lambda: state if (state := present(second['id'])) and state['minimized'] and not state['visible']
                      else None, 'the action minimizes the original second surface')
        assert hidden['pid'] == second['pid'] and hidden['buffer'] == second['buffer']
        wait(lambda: second['id'] not in desk.control.request('metrics')['presented_windows'],
             'the renderer stops presenting the minimized window')
        wait(lambda: (other := present(first['id'])) and other['visible'] and other['active'],
             'the independent first window remains visible and receives focus')
        NOTES['note_state'](desk.run, first, original_text, name='A.txt')
        if attempt == 1:
            previous = SESSION.read(desk.run/'session.json')
            assert SESSION.command(desk.run, 'restart-shell').returncode == 0

            def replacement():
                current = SESSION.read(desk.run/'session.json')
                if current.get('shell_status') != 'running' or current['shell_pid'] == previous['shell_pid']:
                    return None
                dock = next((window for window in desk.state()['windows'] if window['shell_panel'] == 'dock'
                             and window['pid'] == current['shell_pid'] and window['mapped'] and window['buffer']), None)
                return current if dock else None

            current = wait(replacement, 'a different Shell process presents its new Dock', 20)
            assert current['compositor_pid'] == previous['compositor_pid']
            assert present(second['id'])['minimized'] and not present(second['id'])['visible']
            assert present(first['id'])['visible']
            result['minimized_shell_restart'] = dict(before=previous['shell_pid'], after=current['shell_pid'],
                                                     compositor=current['compositor_pid'])
        restores.append(activate_window_menu(desk.control, desk.run, second['id'], desk.send))
        restored = wait(lambda: state if (state := present(second['id'])) and state['active'] and state['visible']
                        and not state['minimized'] and not state['layout_pending'] else None,
                        'the restored second surface is visible and active')
        assert {key: restored[key] for key in ('pid', 'x', 'y', 'width', 'height', 'buffer')} == {
            key: second[key] for key in ('pid', 'x', 'y', 'width', 'height', 'buffer')}, restored
        wait(lambda: second['id'] in desk.control.request('metrics')['presented_windows'],
             'the renderer again presents the original second window')
        wait(lambda: NOTES['diagnostic'](desk.run, second, 2)[1].get('focused'),
             'the restored second editor receives actual keyboard focus')
        edit('!')
        second_draft += '!'
        NOTES['note_state'](desk.run, second, second_draft, dirty=True, slot=2)
    result['title_menu_dock_restores'] = restores
    record('keyboard Dock restores preserve the original minimized window and draft before and after Shell restart')
    desk.send('key', 'ctrl+a', 'BackSpace')
    NOTES['note_state'](desk.run, second, '', slot=2)
    click(second,'close',title_bar=True)
    wait(lambda: not present(second['id']), 'the title bar closes only the new Notes window')
    activate_window_menu(desk.control,desk.run,first['id'],desk.send)
    record('the compact menu opens an independent Notes window, whose title bar closes it')

    wide = resize(initial['width'],initial['height'])
    restored = wait(lambda: fits(first['id'],wide,'restored',(600,400)), 'the original floating size returns')
    assert restored['pid'] == first['pid'] and (restored['x'],restored['y']) == (first['x'],first['y'])
    NOTES['note_state'](desk.run,first,original_text,name='A.txt')
    record('widening restores the original floating rectangle and document')

    narrow = resize(320,240)
    resized = wait(lambda: fits(first['id'],narrow,'before_reopen',(184,212)), 'the saved Notes window fits again')
    click(resized,'close',title_bar=True)
    wait(lambda: any(row.get('pid') == first['pid'] and row.get('exit_code') == 0
                     for row in NOTES['application'].service(desk.run).get('launches',[])),
         'the original saved Notes process exits normally')
    reopened = desk.open_app('Luma Notes',NOTES['APP'],desktop_id=NOTES['DESKTOP'])
    assert (reopened['id'],reopened['pid']) != (first['id'],first['pid'])
    wait(lambda: reopened['id'] in desk.control.request('metrics')['presented_windows'],
         'the first compact buffer of the replacement Notes window is presented')
    assert fits(reopened['id'],narrow,'reopened',(184,212)), result.get('reopened')
    assert saved.read_text() == original_text
    record('a new Notes process opens directly at the native compact dimensions')

    first = reopened
    resized = resize_window_height(reopened, 152)
    wait(lambda: NOTES['diagnostic'](desk.run, first)[1].get('focused'), 'the new Notes editor receives focus')
    short_draft = 'Edge draft'
    desk.send('key', 'ctrl+a')
    edit(short_draft)
    NOTES['note_state'](desk.run, first, short_draft, dirty=True)
    desk.send('key', 'alt+space')
    for label in ('Fill work area', 'Center', 'Enter fullscreen', 'Minimize', 'Close'):
        row = wait(lambda: focused_window_action(label), 'the short window focuses '+label)
        result.setdefault('short_window_menu', {})[label] = row['menuSelectionRect']
        assert contained(row['menuSelectionRect'], 184, 152), row
        if label != 'Close':
            desk.send('key', 'Down')
    desk.send('key', 'Home')
    wait(lambda: focused_window_action('Fill work area'), 'Home focuses the first enabled action')
    desk.send('key', 'End')
    last = wait(lambda: focused_window_action('Close'), 'End focuses the last enabled action')
    assert contained(last['menuSelectionRect'], 184, 152), last
    position = painted_selection(last, 'Close', 'notes-short-window-menu-end.png')
    result['short_window_end_highlight'] = dict(point=position, rgb=accent)
    desk.send('key', 'Escape')
    wait(lambda: NOTES['diagnostic'](desk.run, first)[1].get('focused'), 'the short window restores its editor focus')
    NOTES['note_state'](desk.run, first, short_draft, dirty=True)
    desk.send('key', 'Home')
    wait(lambda: NOTES['diagnostic'](desk.run, first)[1].get('selection') == [0, 0],
         'Home again moves the caret when the menu is closed')
    desk.send('key', 'End')
    end = len(short_draft)
    wait(lambda: NOTES['diagnostic'](desk.run, first)[1].get('selection') == [end, end],
         'End again moves the caret when the menu is closed')
    record('all window actions fit at the minimum height and Home and End reach the first and last enabled actions')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input',action='store_true')
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--high-contrast', action='store_true')
    parser.add_argument('--installed-bundle',nargs=2,metavar=('STORE','NAME'))
    parser.add_argument('--default-desktop', action='store_true',
                        help='Check the initial document on a fresh desktop instead of compact layout')
    args = parser.parse_args()
    if args.default_desktop and (args.high_contrast or args.scheme != 'light'):
        parser.error('a new profile supplies its own appearance')
    directory = Path(tempfile.mkdtemp(prefix='notes-compact-',dir=ROOT/'.local/verification'))
    print(directory,flush=True)
    home, run, profile = directory/'home', directory/'live', directory/'profile'
    home.mkdir(mode=0o700)
    if not args.default_desktop:
        SessionProfile(profile).close()
        config = profile/'config/luma'
        config.mkdir(mode=0o700)
        write_private_json(config/'appearance.json',dict(version=1,scheme=args.scheme,dock_size='large',
                                                        high_contrast=args.high_contrast,
                                                        dock_position='right' if args.remote_input else 'left'))
    refs = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    result = dict(passed=False,default_desktop=args.default_desktop,remote_input=args.remote_input,scheme=args.scheme,
                  high_contrast=args.high_contrast,checks=[])

    def record(name):
        result['checks'].append(name)
        print(name,flush=True)

    try:
        launcher, product = None, ROOT
        if args.installed_bundle:
            store, name = args.installed_bundle
            release = Releases(Path(store))
            product, result['bundle'] = release.validate(name)
            launcher = [sys.executable,'-B',str(ROOT/'scripts/releasectl.py'),'--store',str(release.store),
                        'launch','--bundle',name,'--']
        files = ('shell/Probe.qml','ui/Luma/WindowTitleBar.qml','shell/main.py','scripts/output_observer.py')
        if not args.installed_bundle:
            files += ('ui/Luma/MenuSurface.qml', 'ui/Luma/qmldir', 'shell/PanelSymbol.qml', 'shell/SymbolShape.qml')
        result['sources'] = {file: hashlib.sha256((product/file).read_bytes()).hexdigest() for file in files}
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        with SESSION.launch(run,home,profile,demo=False,remote=args.remote_input,
                            extra_args=('--profile','release'),extra_env={'LUMA_VERIFY_NOTE_DIGEST':'1'},
                            launcher=launcher,session_root=product) as (process,session):
            result['core'] = session['compositor_build']
            if args.installed_bundle:
                core = Path('/proc',str(session['compositor_pid']),'exe').resolve()
                assert core.is_relative_to(product)
                assert Path('/proc',str(session['shell_pid']),'cwd').resolve() == product
                result['running_core_sha256'] = hashlib.sha256(core.read_bytes()).hexdigest()
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session,run,control) if args.remote_input else None
                try:
                    tokens = json.loads((product/'ui/tokens.json').read_text())
                    colors = palette_colors(tokens, Preferences(high_contrast=args.high_contrast), args.scheme)
                    accent = tuple(bytes.fromhex(colors['accent'].removeprefix('#')))
                    exercise(SESSION.Desktop(run,session,control,remote),result,record,directory,accent)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        result['notes_binding_loops'] = [line for log in (run/'applications').glob('*/output.log')
                                         for line in log.read_text().splitlines()
                                         if 'shell/Probe.qml' in line and 'Binding loop' in line]
        assert not result['notes_binding_loops'], result['notes_binding_loops']
        record('the private Notes session exits and leaves the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (directory/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__ == '__main__':
    main()
