#!/usr/bin/env python3
"""Verify Files browsing before and after resizing to a short work area."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from preview_fixtures import PDF_SCAN_TEXT, PROTECTED_PASSWORD, bookmarked_pdf, create, pdf_page_text_fixture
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
    desk.send('key', 'ctrl+Down')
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
    # The compact Dock leaves 152 px at 320x240. Keep testing a 92 px client.
    short_height = 240 if result['320x240']['height'] == 92 else 180
    resize(320, short_height, compact=True)
    client = dict(x=0, y=0, width=320, height=92)
    assert result[f'320x{short_height}']['height'] == client['height']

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
    desk.send('key', 'Home')

    def rename_ready():
        files = state()
        return (not files['busy'] and files['ui']['generation'] == files['generation']
                and files['ui']['listingFocused']
                and [files['rows'][row]['name'] for row in files['selected_rows']] == ['Short Folder'])

    wait(rename_ready, 'the reader has published and selected the original folder before Rename')
    desk.send('key', 'F2')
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
    resize(320, short_height, compact=True)
    assert len(state()['tabs']) == 2
    record('Queue stays accessible and closing it restores the unscaled short browser')

    desk.send('key', 'ctrl+l', 'Return', 'Home')
    wait(lambda: ui().get('listingFocused') and state().get('selected_rows') == [0], 'the renamed folder is selected for Copy')
    click('compactActionsButton')
    wait(lambda: ui().get('compactActionsOpen'), 'the short Actions menu opens for the selected folder')
    reach_action('shortQueue')
    last_action = 'openFolderInTerminal' if any(
        item['name'] == 'openFolderInTerminal' for item in ui()['compactActions']) else 'newWindowTask'
    desk.send('key', 'End')
    wait(lambda: focused_action(last_action), 'End from the short Queue row reaches the final Actions item')
    view = ui()
    result['short_actions_end'] = dict(viewport=view['compactActionsViewport'],
                                      item=next(item['geometry'] for item in view['compactActions']
                                                if item['name'] == last_action))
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
    resize(320, short_height, compact=True)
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
    resize(320, short_height, compact=True)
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


def exercise_preview(desk, home, result, record, *, rotate_pdf=False, pdf_fit=False, pdf_outline=False, pdf_ocr=False):
    def state():
        return SESSION['read'](desk.run/'files-state.json')

    def ui():
        return state().get('ui', {})

    def shot(name):
        session = desk.session
        return capture(session['display'], session['xauthority'], desk.run/name if name else None,
                       session['host_window'])

    def contained(box, area):
        return all(area[axis] <= box[axis] < box[axis] + box[extent] <= area[axis] + area[extent]
                   for axis, extent in (('x', 'width'), ('y', 'height')))

    def click(control):
        geometry = wait(lambda: ui().get(control), f'actual {control} geometry')
        desk.click(desk.window(FILES), geometry)

    def tool_in_view(control):
        view = ui()
        viewport = view.get('previewToolsViewport')
        return viewport and view.get(control) and contained(view[control], viewport)

    def ready(name, kind, status='ready', *, page=None):
        def opened():
            browser = state()
            preview = browser.get('preview', {})
            return (browser if browser.get('ui', {}).get('previewOpened') and not preview.get('busy')
                    and (preview.get('name'), preview.get('kind'), preview.get('status')) == (name, kind, status)
                    and (page is None or preview.get('page') == page)
                    else None)
        return wait(opened, f'actual {name} preview is {status}' + (f' on page {page}' if page else ''), 25)

    original = desk.open_app('Files', FILES)
    wait(lambda: state().get('path') == str(home) and not state().get('busy'), 'Files opens its fixture home')
    desk.send('key', 'Home', 'space')
    ready('01-text.txt', 'text')
    wait(lambda: ui().get('previewTextPrefix', '').startswith('<b>Literal preview'), 'literal text reaches the window')
    desk.send('key', 'ctrl+f')
    wait(lambda: ui().get('previewFindOpen'), 'Ctrl+F opens the actual search editor')
    desk.send('type', '--clearmodifiers', '--', 'Literal')
    desk.send('key', 'Return')
    match = '1 of 1 matches'
    wait(lambda: ui().get('previewFindStatus') == match, 'the actual search highlights the literal match')

    def resize(width, height, *, short, evidence=None):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)

        def settled():
            snapshot = desk.state()
            output = snapshot['outputs'][0]
            window = next((entry for entry in snapshot['windows'] if entry['id'] == original['id']), None)
            view = ui()
            frame = view.get('resizeFrame', {})
            if ((output['width'], output['height']) != (width, height) or not window or not window['active']
                    or not window.get('buffer') or window['layout_pending'] or not view.get('previewOpened')
                    or tuple(frame.get(axis) for axis in ('width', 'height')) != (window['width'], window['height'])):
                return None
            return dict(window=window, area=output['work_area'], view=view)

        measured = wait(settled, f'original preview settles after the output changes to {width}×{height}')
        window, area, view = (measured[key] for key in ('window', 'area', 'view'))
        extent = window['width'], window['height']
        result.setdefault(f'{width}x{height}', []).append(dict(
            area=area, window={key: window[key] for key in ('width', 'height', 'id', 'pid', 'buffer')},
            view={key: value for key, value in view.items() if key.startswith('preview') and key != 'previewTextPrefix'}))
        if evidence:
            shot(evidence)
        if short:
            assert extent == (area['width'], area['height']), (extent, area)
        assert extent == (window['buffer']['width'], window['buffer']['height']), (extent, window['buffer'])
        assert original['pid'] == window['pid']
        return dict(x=0, y=0, width=extent[0], height=extent[1])

    def fits(client, *controls):
        def geometry():
            view = ui()
            frame = view.get('previewFrame')
            return (frame and contained(frame, client)
                    and all(view.get(key) and contained(view[key], frame) for key in controls))
        wait(geometry, 'all named controls fit inside the actual preview frame')

    for height in (240, 360, 240):
        client = resize(320, height, short=True, evidence=f'preview-layout-320x{height}.png')
        fits(client, 'previewViewport', 'previewFindQuery', 'previewClose', 'previewTools')
        assert ui()['previewFindStatus'] == match and ui()['previewFindQuery']['focused']

        def match_fits():
            view = ui()
            selection = view['previewTextMatch']
            top = selection['y'] - selection['scrollY']
            return 0 <= top < top + selection['height'] <= view['previewViewport']['height']

        wait(match_fits, 'the complete highlighted line fits the short viewport')
        shot(f'preview-find-320x{height}.png')
    desk.send('key', 'Return')
    wait(lambda: ui().get('previewFindStatus') == match, 'Find still searches the original query after resizing')
    record('real text and Find retain the original buffer, query, match and focus at 320×360 and 320×240')

    desk.send('key', 'Escape')
    wait(lambda: ui().get('previewOpened') and not ui().get('previewFindOpen'), 'Escape closes Find first')
    click('previewTools')
    wait(lambda: ui().get('previewToolsOpen'), 'the short preview opens its tool panel')
    fits(client, 'previewToolsViewport', 'previewNext', 'previewClose')
    wait(lambda: tool_in_view('previewNext'), 'Next file is not clipped by the tool viewport')
    click('previewNext')
    ready('02-image.png', 'image')
    desk.send('key', 'Escape')
    wait(lambda: ui().get('previewOpened') and not ui().get('previewToolsOpen'), 'Escape closes Tools first')
    wait(lambda: ui().get('previewImagePainted', {}).get('height', 0) > 12, 'real raster pixels fit the short preview')
    desk.send('key', 'ctrl+equal')
    wait(lambda: ui().get('previewZoom') == 1.5, 'the original image shortcut zooms while Tools is closed')
    wait(lambda: ui().get('previewImageStatus') == 1, 'the zoomed raster has reached Qt')
    shot('preview-image-short.png')
    record('short Tools navigates files and Escape restores the raster and its keyboard shortcuts')

    click('previewTools')
    click('previewNext')
    ready('03-pages.pdf', 'pdf')
    click('previewTools')
    wait(lambda: not ui().get('previewToolsOpen'), 'the PDF viewport is visible')
    click('previewTools')
    wait(lambda: ui().get('previewToolsViewport', {}).get('focused'), 'opening Tools focuses its scroll viewport')
    def scroll_to_document_tool(control):
        initial_y = ui()[control]['y']
        desk.send('key', 'Page_Down')

        def document_row_scrolled():
            view = ui()
            field, viewport = view[control], view['previewToolsViewport']
            center = field['y'] + field['height'] / 2
            return (field['y'] < initial_y and viewport['y'] <= center < viewport['y'] + viewport['height']
                    and field['y'] < viewport['y'] + viewport['height'] / 2)

        wait(document_row_scrolled, f'the keyboard scroll reaches {control}')
        click(control)

    scroll_to_document_tool('previewPageNumber')
    wait(lambda: tool_in_view('previewPageNumber') and ui()['previewPageNumber']['focused'],
         'the document row scrolls the focused page field entirely into view')
    desk.send('key', 'Tab')
    wait(lambda: tool_in_view('previewPageNext') and ui()['previewPageNext']['focused'],
         'Tab moves to the visible Next Page button')
    shot('preview-tools-short.png')
    click('previewPageNext')
    ready('03-pages.pdf', 'pdf', page=2)
    click('previewTools')
    wait(lambda: not ui().get('previewToolsOpen'), 'Hide tools returns focus to the PDF')
    desk.send('key', 'Page_Up')
    ready('03-pages.pdf', 'pdf', page=1)
    desk.send('key', 'Page_Down')
    ready('03-pages.pdf', 'pdf', page=2)
    desk.send('key', 'ctrl+0')

    def painted_pdf():
        view = ui()
        if view.get('previewZoom') != 1 or view.get('previewImageStatus') != 1:
            return None
        if state()['preview'].get('busy') or not view.get('previewImagePainted', {}).get('width'):
            return None
        return view

    view = wait(painted_pdf, 'the fitted PDF has reached Qt')
    result['short_pdf_fit'] = {key: view[key] for key in (
        'previewViewport', 'previewImagePainted', 'previewImageSize', 'previewImageScroll')}
    at_top = shot('preview-pdf-short.png')
    assert abs(view['previewImagePainted']['width'] - view['previewViewport']['width']) <= 1, result['short_pdf_fit']
    assert view['previewImageSize']['width'] >= view['previewViewport']['width'] - 1, result['short_pdf_fit']
    assert view['previewImagePainted']['height'] > 2 * view['previewViewport']['height'], result['short_pdf_fit']
    top = view['previewImageScroll']['y']
    assert top == 0, result['short_pdf_fit']
    desk.send('key', 'Down', 'Down')
    wait(lambda: ui()['previewImageScroll']['y'] >= top + 80, 'the original PDF pans vertically at fit width')

    window = desk.window(FILES)
    viewport = view['previewViewport']
    x = round(window['x'] - window['geometry_offset']['x'] + viewport['x'])
    y = round(window['y'] - window['geometry_offset']['y'] + viewport['y'])
    reading_area = (x + 3, y + 3, x + round(viewport['width']) - 3, y + round(viewport['height']) - 3)
    before = at_top.crop(reading_area).tobytes()

    def visible_text():
        image = shot(None)
        crop = image.crop(reading_area)
        dark_pixels = sum(crop.convert('L').histogram()[:50])
        return image if crop.tobytes() != before and dark_pixels > 25 else None

    panned = wait(visible_text, 'the text painted farther down page two is readable in the output pixels')
    panned.save(desk.run/'preview-pdf-panned.png')
    result['short_pdf_fit']['panned_y'] = ui()['previewImageScroll']['y']
    record('short PDF Fit renders to the viewport width and keeps the rest of the page reachable by panning')

    if rotate_pdf:
        def focus_rotation():
            click('previewTools')
            wait(lambda: ui()['previewToolsViewport'].get('focused'), 'short Tools takes focus')
            scroll_to_document_tool('previewFit')
            desk.send('key', 'Tab')
            wait(lambda: ui()['previewRotate']['focused'] and tool_in_view('previewRotate'),
                 'Tab scrolls the focused Rotate button fully into view')

        focus_rotation()
        desk.send('key', 'space')
        click('previewTools')

        def rotated_fit(angle):
            view = painted_pdf()
            return view if view and not view['previewToolsOpen'] and view['previewPdfRotation'] == angle else None

        rotated = wait(lambda: rotated_fit(90), 'the sideways PDF is fitted after hiding Tools')
        assert state()['preview']['page'] == 2
        assert abs(rotated['previewImagePainted']['height'] - rotated['previewViewport']['width']) <= 1
        assert rotated['previewImageSize']['height'] >= rotated['previewViewport']['width'] - 1
        expected = (rotated['previewImagePainted']['width'] - rotated['previewViewport']['height']) / 2
        assert abs(rotated['previewImageScroll']['y'] - expected) <= 2
        result['short_pdf_rotated'] = {key: rotated[key] for key in (
            'previewPdfRotation', 'previewViewport', 'previewImagePainted', 'previewImageSize', 'previewImageScroll')}
        shot('preview-pdf-rotated-short.png')
        focus_rotation()
        for angle in (180, 270, 0):
            desk.send('key', 'space')
            wait(lambda: ui()['previewPdfRotation'] == angle, f'the short PDF rotation reaches {angle} degrees')
        click('previewTools')
        wait(lambda: rotated_fit(0), 'the original orientation returns to Fit')
        record('short Tools can rotate the original PDF and the actual raster fits width and keeps its reading position')

    if pdf_fit:
        def choose_fit():
            click('previewTools')
            wait(lambda: ui()['previewToolsViewport'].get('focused'), 'short Tools takes focus before changing fit')
            scroll_to_document_tool('previewPageNumber')
            wait(lambda: ui()['previewPageNumber']['focused'], 'the page number receives focus')
            for _ in range(8):
                if ui()['previewPdfFit']['focused']:
                    break
                desk.send('key', 'Tab')
                time.sleep(.12)
            wait(lambda: ui()['previewPdfFit']['focused'] and tool_in_view('previewPdfFit'),
                 'Tab scrolls the full fit mode button into short Tools')
            previous = ui()['previewPdfFitMode']
            desk.send('key', 'space')
            wait(lambda: ui()['previewPdfFitMode'] != previous, 'Space selects the other fit mode')
            click('previewTools')

        def fitted(mode):
            view = painted_pdf()
            if view and not view['previewToolsOpen'] and view['previewPdfFitMode'] == mode:
                return view

        choose_fit()
        whole = wait(lambda: fitted('page'), 'the complete original PDF page is visible in the short viewport')
        assert not whole['previewPdfFitsWidth'] and state()['preview']['page'] == 2
        assert whole['previewImagePainted']['width'] <= whole['previewViewport']['width']
        assert abs(whole['previewImagePainted']['height'] - whole['previewViewport']['height']) <= 1
        assert whole['previewImageScroll']['x'] == whole['previewImageScroll']['y'] == 0
        shot('preview-pdf-whole-page-short.png')
        choose_fit()
        wide = wait(lambda: fitted('width'), 'the same PDF page returns to width fit')
        assert wide['previewPdfFitsWidth'] and state()['preview']['page'] == 2
        assert abs(wide['previewImagePainted']['width'] - wide['previewViewport']['width']) <= 1
        assert wide['previewImageSize']['width'] >= wide['previewViewport']['width'] - 1
        desk.send('key', 'ctrl+0')
        wait(lambda: fitted('auto'), 'Ctrl+0 returns to automatic fit without losing the page')
        keys = ('previewPdfFitMode', 'previewPdfFitsWidth', 'previewViewport', 'previewImagePainted', 'previewImageSize')
        result['short_pdf_fit_modes'] = {mode: {key: fitted_view[key] for key in keys}
                                         for mode, fitted_view in (('page', whole), ('width', wide))}
        record('short Tools can fit the entire PDF page, restore its full reading width and return to automatic sizing')

    def pdf_viewport_after(previous_height):
        browser = state()
        preview, view = browser['preview'], browser['ui']
        if (preview['busy'] or preview['status'] != 'ready' or preview.get('page') != 2
                or view['previewImageStatus'] != 1 or view['previewViewport']['height'] <= 64):
            return None
        height = round(view['previewViewport']['height'])
        if preview['request_height'] != height or height == previous_height:
            return None
        return dict(height=height, width=round(view['previewViewport']['width']),
                    generation=preview['generation'], image_url=preview['image_url'])

    resize(320, 360, short=True)
    original_page = wait(lambda: pdf_viewport_after(28), 'the resized reading area still fits the PDF to its width')
    result['pdf_height_changes'] = [original_page]
    desk.send('key', 'ctrl+f')
    wait(lambda: ui().get('previewFindQuery', {}).get('focused'), 'the short PDF focuses its search field')
    opened = wait(lambda: pdf_viewport_after(original_page['height']), 'Find changes only the PDF reading height')
    result['pdf_height_changes'].append(opened)
    assert opened == dict(original_page, height=opened['height']), result['pdf_height_changes']
    desk.send('type', '--clearmodifiers', '--', 'PDF Page Two')
    desk.send('key', 'Return')
    wait(lambda: ui().get('previewFindStatus') == '1 of 1 matches', 'the PDF search finds the original page title')
    resize(320, 380, short=True)
    taller = wait(lambda: pdf_viewport_after(opened['height']), 'the search result survives a taller short output')
    result['pdf_height_changes'].append(taller)
    assert taller == dict(original_page, height=taller['height']), result['pdf_height_changes']
    assert ui()['previewFindQuery']['focused'] and ui()['previewFindStatus'] == '1 of 1 matches'
    desk.send('key', 'Escape')
    closed = wait(lambda: pdf_viewport_after(taller['height']), 'dismissing Find restores the PDF reading height')
    result['pdf_height_changes'].append(closed)
    assert closed == dict(original_page, height=closed['height']), result['pdf_height_changes']
    record('height changes during short PDF search keep the original rendered page and match')

    regular = resize(960, 720, short=False)
    fits(regular, 'previewViewport', 'previewPageNext', 'previewClose')
    ready('03-pages.pdf', 'pdf', page=2)

    def whole_page_fits():
        view = painted_pdf()
        return view and view['previewImagePainted']['height'] <= view['previewViewport']['height'] + 1

    wait(whole_page_fits, 'the regular preview restores PDF whole-page fit')
    desk.send('key', 'Page_Up')
    ready('03-pages.pdf', 'pdf', page=1)
    record('actual PDF retains its selected page and controls while restoring the regular layout')

    click('previewNext')
    ready('15-protected.pdf', 'pdf', 'password_required')
    wait(lambda: ui().get('previewPassword', {}).get('focused'), 'protected PDF initially focuses the password')
    half = len(PROTECTED_PASSWORD) // 2
    desk.send('type', '--clearmodifiers', '--', PROTECTED_PASSWORD[:half])
    client = resize(320, 240, short=True)
    fits(client, 'previewPassword', 'previewClose', 'previewTools')
    click('previewTools')
    wait(lambda: ui().get('previewToolsOpen'), 'Tools opens while the password has a draft')
    desk.send('key', 'Escape')
    wait(lambda: ui().get('previewPassword', {}).get('focused'), 'Hide tools restores password focus')
    desk.send('type', '--clearmodifiers', '--', PROTECTED_PASSWORD[half:])
    desk.send('key', 'Return')
    ready('15-protected.pdf', 'pdf')
    click('previewTools')
    wait(lambda: tool_in_view('previewRetry'), 'Retry fits the short tools')
    # Reopen via Previous/Next so the original document requires a fresh password.
    click('previewPrevious')
    ready('03-pages.pdf', 'pdf')
    click('previewNext')
    ready('15-protected.pdf', 'pdf', 'password_required')
    desk.send('key', 'Escape')
    wait(lambda: ui().get('previewPassword', {}).get('focused'), 'the reopened PDF requests a password on the short output')
    desk.send('type', '--clearmodifiers', '--', 'incorrect')
    desk.send('key', 'Return')
    wait(lambda: ui().get('previewPasswordPrompt', '').startswith('Incorrect PDF password'),
         'the visible short editor identifies a rejected password')
    click('previewClose')
    wait(lambda: not ui().get('previewVisible') and ui().get('listingFocused'),
         'clicking Close restores the original Files list')
    record('short PDF passwords preserve the draft through resizing and Tools and show an incorrect password in place')

    desk.send('key', 'Home', 'space')
    ready('01-text.txt', 'text')
    fits(client, 'previewViewport', 'previewClose')
    buffer = desk.window(FILES)['buffer']
    assert all(buffer[key] == client[key] for key in ('width', 'height')), (buffer, client)
    desk.send('key', 'Escape')
    wait(lambda: not ui().get('previewVisible') and ui().get('listingFocused'), 'Escape returns to the short Files list')
    record('Space and Escape open and close Quick Preview directly on the 320×240 output')

    if pdf_outline:
        def focus_pdf_tool(control):
            click('previewTools')
            wait(lambda: ui()['previewToolsViewport'].get('focused'), 'short Tools focuses its scroll viewport')
            scroll_to_document_tool('previewPageNumber')
            wait(lambda: ui()['previewPageNumber']['focused'], 'the page field is focused')
            for _ in range(16):
                if ui()[control]['focused']:
                    break
                desk.send('key', 'Tab')
                time.sleep(.12)
            wait(lambda: ui()[control]['focused'] and tool_in_view(control), f'Tab fully reveals {control}')

        def open_contents(entries=3):
            focus_pdf_tool('previewContents')
            desk.send('key', 'space')
            wait(lambda: ui()['previewOutlineOpen'] and ui()['previewOutline']['focused']
                 and len(state()['preview']['pdf_outline']['entries']) == entries, 'short Tools opens the original PDF bookmarks')

        desk.send('key', 'End', 'Up', 'Up', 'Up', 'space')
        ready('21-outline.pdf', 'pdf', page=1)
        open_contents()
        desk.send('key', 'End')
        wait(lambda: ui()['previewOutlineIndex'] == 2 and contained(ui()['previewOutlineEntry'], ui()['previewOutline']),
             'the last bookmark scrolls completely into view')
        shot('preview-contents-short.png')
        result['short_pdf_outline'] = {key: ui()[key] for key in (
            'previewOutline', 'previewOutlineIndex', 'previewOutlineEntry')}
        desk.send('key', 'Return')
        ready('21-outline.pdf', 'pdf', page=3)
        assert not ui()['previewOutlineOpen']
        open_contents()
        click('previewTools')
        wait(lambda: not ui()['previewOutlineOpen'] and ui()['previewOpened'], 'Back returns to the open short PDF')
        assert state()['preview']['page'] == 3
        record('the 320 by 240 preview opens Contents through Tools, scrolls and follows a bookmark, then returns with Back')

        desk.send('key', 'Escape')
        wait(lambda: not ui().get('previewVisible') and ui().get('listingFocused'), 'the short Files list regains focus')
        desk.send('key', 'End', 'Up', 'Up', 'space')
        ready('23-outline-positions.pdf', 'pdf', page=1)
        open_contents(5)
        desk.send('key', 'Home', 'Down', 'Return')
        ready('23-outline-positions.pdf', 'pdf', page=2)

        def short_anchor(fraction):
            view = ui()
            scroll, box = view['previewImageScroll'], view['previewViewport']
            expected = min(scroll['height'] - box['height'], view['previewImagePainted']['height'] * fraction)
            return scroll if not view['previewOutlineOpen'] and abs(scroll['y'] - expected) <= 2 else None

        first = wait(lambda: short_anchor(.45), 'the short preview reaches the first anchored section')
        generation = state()['preview']['generation']
        open_contents(5)
        desk.send('key', 'Down', 'Return')
        second = wait(lambda: short_anchor(.7375), 'a same-page bookmark scrolls the short preview to its target')
        assert state()['preview']['page'] == 2 and state()['preview']['generation'] == generation
        result['short_pdf_outline_positions'] = [first['y'], second['y']]
        shot('preview-bookmark-position-short.png')
        record('short Contents follows two positions on the same page without asking for a new raster')
        focus_pdf_tool('previewPdfBack')
        click('previewPdfBack')
        restored = wait(lambda: short_anchor(.45), 'short Tools goes back to the earlier position')
        focus_pdf_tool('previewPdfForward')
        click('previewPdfForward')
        resumed = wait(lambda: short_anchor(.7375), 'short Tools goes forward to the later position')
        assert state()['preview']['page'] == 2 and state()['preview']['generation'] == generation
        result['short_pdf_history'] = [restored['y'], resumed['y']]
        record('short Tools restores both reading positions from PDF history without rerendering')
        desk.send('key', 'Escape')
        wait(lambda: not ui().get('previewVisible') and ui().get('listingFocused'), 'closing history returns to the list')
        desk.send('key', 'End', 'Up', 'space')
        ready('25-labelled-pages.pdf', 'pdf', page=1)
        click('previewTools')
        wait(lambda: ui()['previewToolsViewport'].get('focused'), 'short Tools takes focus before page entry')
        scroll_to_document_tool('previewPageNumber')
        wait(lambda: ui()['previewPageNumber']['focused'] and tool_in_view('previewPageNumber')
             and ui()['previewPageNumberText'] == 'i', 'the focused compact field shows the Roman page label')
        desk.send('key', 'ctrl+a', '1', 'Return')
        ready('25-labelled-pages.pdf', 'pdf', page=2)
        wait(lambda: not ui()['previewToolsOpen'] and state()['preview']['page_label'] == '1',
             'entering a page label on a short screen returns to the resolved page')
        result['short_pdf_page_label'] = dict(label=state()['preview']['page_label'], page=state()['preview']['page'])
        record('short Tools accepts a printed numeric PDF label and returns to the corresponding physical page')
        desk.send('key', 'Escape')
        wait(lambda: not ui().get('previewVisible') and ui().get('listingFocused'), 'the labelled PDF closes')
        desk.send('key', 'End', 'space')
        ready('26-page-text.pdf', 'pdf', page=1)
        focus_pdf_tool('previewPdfPageText')
        click('previewPdfPageText')
        wait(lambda: (view := ui())['previewPdfPageTextOpen'] and not view['previewToolsOpen']
             and view['previewReadOnly'] and view['previewTextLength'] == len('Visible page <text>'),
             'short Tools can read the current PDF page as selectable text')
        result['short_pdf_page_text'] = dict(length=ui()['previewTextLength'], page=state()['preview']['page'])
        shot('preview-pdf-page-text-short.png')
        desk.send('key', 'Escape')
        wait(lambda: not ui()['previewPdfPageTextOpen'] and state()['preview']['page'] == 1,
             'Escape restores the short PDF page')
        record('short Tools opens and closes the read-only PDF Page Text view')
        if pdf_ocr:
            focus_pdf_tool('previewPageNumber')
            desk.send('key', 'ctrl+a', '3', 'Return')
            ready('26-page-text.pdf', 'pdf', page=3)
            focus_pdf_tool('previewPdfPageText')
            click('previewPdfPageText')
            wait(lambda: ui()['previewPdfPageTextOpen'] and not ui()['previewTextLength']
                 and ui()['previewPdfPageTextMessage'] == 'This page has no selectable text.',
                 'short Page Text offers OCR for the image-only page')
            focus_pdf_tool('previewPdfRecognize')
            click('previewPdfRecognize')
            wait(lambda: ui()['previewPdfTextRecognized'] and not ui()['previewToolsOpen']
                 and ui()['previewTextLength'] == len(PDF_SCAN_TEXT), 'short Tools returns to the recognized page text')
            result['short_pdf_page_ocr'] = dict(length=ui()['previewTextLength'], page=state()['preview']['page'])
            shot('preview-pdf-page-ocr-short.png')
            record('short Tools runs explicit OCR and restores the PDF text view at 320 by 240')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--preview', action='store_true', help='exercise Quick Preview instead of file tasks')
    parser.add_argument('--rotate-pdf', action='store_true', help='also verify PDF view rotation in the short preview')
    parser.add_argument('--pdf-fit', action='store_true', help='also verify explicit width and page fit in the short preview')
    parser.add_argument('--pdf-outline', action='store_true', help='also verify the PDF contents panel on a short output')
    parser.add_argument('--pdf-ocr', action='store_true', help='also verify PDF page text recognition on a short output')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    args.pdf_outline = args.pdf_outline or args.pdf_ocr
    args.preview = args.preview or args.rotate_pdf or args.pdf_fit or args.pdf_outline
    base = Path(tempfile.mkdtemp(prefix='files-short-output-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    if args.preview:
        fixture = base/'fixture'
        create(fixture, protected=True)
        home.mkdir(mode=0o700)
        for name in ('01-text.txt', '02-image.png', '03-pages.pdf', '15-protected.pdf'):
            shutil.move(fixture/name, home/name)
        if args.pdf_outline:
            bookmarked_pdf(home/'21-outline.pdf')
            bookmarked_pdf(home/'23-outline-positions.pdf', positioned=True)
            bookmarked_pdf(home/'25-labelled-pages.pdf', page_label_prefix='#A-')
            pdf_page_text_fixture(home/'26-page-text.pdf')
        shutil.rmtree(fixture)
    else:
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
    result['dialog_qml_sha256'] = {name: hashlib.sha256((product/'files'/name).read_bytes()).hexdigest()
                                   for name in ('FilePreviewPanel.qml', 'FileTaskDialog.qml', 'TaskDialogScroll.qml')
                                   if (product/'files'/name).is_file()}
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
                    if args.preview:
                        exercise_preview(desk, home, result['layout'], record,
                                         rotate_pdf=args.rotate_pdf, pdf_fit=args.pdf_fit, pdf_outline=args.pdf_outline,
                                         pdf_ocr=args.pdf_ocr)
                    else:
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
