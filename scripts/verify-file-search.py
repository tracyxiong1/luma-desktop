#!/usr/bin/env python3
"""Exercise incremental filename and document search in a real session."""
import argparse
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
import configparser
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import time

from application_content import FOLDER_HANDLER
from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation_dock import bottom_dock_width
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DOCUMENTS = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))


def exercise(desk, home, document, restricted, record, *, short_results=None, short_height=280):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def dock():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                     and w['visible'] and w['buffer']), None)

    def query(text):
        if not shell().get('catalog_popup_visible'):
            button = wait(lambda: shell()['switcher_ui']['buttons']['launcher'], 'Launcher button')
            desk.click(wait(dock, 'mapped Dock'), button)
        wait(lambda: shell()['switcher_ui'].get('catalog_popup_native_focused')
             and shell()['switcher_ui']['catalog_actions']['search_focused'], 'focused Launcher search')
        desk.send('key', 'ctrl+a', 'BackSpace')
        wait(lambda: shell()['catalog_query'] == '', 'original search cleared')
        request = shell()['file_search']['request']
        desk.send('type', '--clearmodifiers', '--', text)
        if text.startswith('??'):
            # The state log intentionally redacts document search terms.
            steps = sum(not character.isspace() for character in text)
            wait(lambda: shell()['catalog_query'] == '??' and shell()['file_search']['request'] >= request + steps,
                 'document query delivered')
        else:
            wait(lambda: shell().get('catalog_query') == text, 'literal query '+text)

    def matches(*expected):
        def current():
            state = shell()
            rows = state['filtered_catalog']
            return state if (not state['file_search']['busy'] and all(row.get('file_result') for row in rows)
                             and {row['name'] for row in rows} == set(expected)) else None
        return wait(current, f'settled results {expected}')

    def chooser(path, handler):
        def prepared():
            item = shell().get('content_open', {})
            index = item.get('selected', -1)
            if (item.get('files') == str(path) and index >= 0 and item['handlers'][index]['desktop_id'] == handler
                    and item.get('ui', {}).get('open', {}).get('enabled')):
                return item['ui']
        ui = wait(prepared, 'chooser ready for '+path.name)
        window = wait(lambda: next((w for w in desk.state()['windows']
                                    if w['title'] == 'Luma Search Open With' and w['visible'] and w['buffer']), None),
                      'actual chooser window')
        wait(lambda: not shell()['catalog_popup_visible'], 'original Launcher closed')
        return window, ui

    def cancel(window, ui):
        desk.click(window, ui['cancel'])
        wait(lambda: not shell()['content_open']['request'], 'real Cancel clears original request')

    def opened(window):
        return window and window['active'] and not shell()['content_open']['request']

    def shot(name):
        session = desk.session
        capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])

    if short_results is not None:
        narrow = (640, 480) if desk.remote else (320, short_height)

        def resize(width, height):
            if desk.remote:
                desk.remote.configure_output(width, height, 1)
            else:
                desk.send('windowsize', '--sync', desk.session['host_window'], width, height)

            def presented():
                output, = desk.state()['outputs']
                panel = shell().get('top_panel', {})
                return ((output['width'], output['height']) == (width, height)
                        and output['configuration_id'] == output['presented_configuration_id']
                        and panel.get('width') == width)

            wait(presented, 'the private single output presents the selected size')

        def focused_result(opening, target, label):
            def current():
                state = shell()
                row = state['switcher_ui']['catalog_actions']
                if (not row['result'] or row['result_desktop_id'] != target
                        or not row['result_focused'] or row['opening'] != opening
                        or not state['switcher_ui']['catalog_popup_native_focused']):
                    return None
                popup = desk.control.request('metrics')['shell_popup_geometry']
                tray = dock()
                width = state['state']['outputs'][0]['width']
                if (not popup or not tray or popup['height'] != min(484, tray['y'] - 36)
                        or not 28 <= popup['y'] < popup['y'] + popup['height'] <= tray['y']
                        or not 0 <= popup['x'] < popup['x'] + popup['width'] <= width):
                    return None
                short_results[label] = dict(row=row, popup=popup, dock=tray['y'])
                title = row['result_title']
                if not label.endswith('_wide') and not desk.remote and short_height == 240:
                    detail = title['detail']
                    start = row['result']['y']
                    if (title['lines'] != 2 or not detail['visible']
                            or not start <= detail['y'] < detail['y'] + detail['height'] <= start + row['result']['height']):
                        return None
                if row['result_in_view'] and not title['truncated']:
                    box = row.get('result_popup_geometry')
                    if (box and 0 <= box['x'] < box['x'] + box['width'] <= popup['width']
                            and 0 <= box['y'] < box['y'] + box['height'] <= popup['height']):
                        return popup, box

            return wait(current, f'the focused original file result is fully visible after {label}')

        resize(1280, 800)
        sentence = 'Luma file search opened original content'
        note = desk.open_app('Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
        for mode, text in [('filename', '? cafe'), ('contents', '?? opened original content')]:
            query(text)
            search = matches(document.name)
            assert search['file_search']['contents'] == (mode == 'contents')
            opening = search['switcher_ui']['catalog_actions']['opening']
            target = search['filtered_catalog'][0]['file_result']
            desk.send('key', 'Down')
            focused_result(opening, target, f'{mode}_wide')
            resize(*narrow)
            popup, box = focused_result(opening, target, f'{mode}_short')
            assert shell()['catalog_query'] == ('??' if mode == 'contents' else text)
            assert note['id'] in {window['id'] for window in desk.state()['windows']}
            if not desk.remote:
                shot(f'{mode}-short-output')
            if desk.remote:
                desk.send('key', 'Return')
            else:
                desk.send('mousemove', round(popup['x'] + box['x'] + box['width']/2),
                          round(popup['y'] + box['y'] + box['height']/2), 'click', 1)
            window, _ = chooser(document, DOCUMENTS['DESKTOP'])
            assert window['width'] == min(600, narrow[0] - 32)
            assert 0 < window['height'] <= narrow[1] - 64

            def fitted_chooser():
                state = shell()['content_open']
                current = state['ui']
                handler = next((item for item in current.get('handlers', [])
                                if item['index'] == state['selected']), None)
                short_results[f'{mode}_chooser'] = dict(window=window['id'], ui=current)
                if (not handler or not handler['in_view'] or not current['list_focused']
                        or not current['open']['enabled'] or current['request'] != state['request']):
                    return None
                if all(0 <= box['x'] < box['x']+box['width'] <= window['width']
                       and 0 <= box['y'] < box['y']+box['height'] <= window['height']
                       for box in (handler, current['cancel'], current['open'], current['defaults'])):
                    return current

            ui = wait(fitted_chooser, 'the chosen handler and confirmation buttons fully fit the short output')
            if not desk.remote and mode == 'contents':
                shot('contents-short-chooser')
            if mode == 'filename':
                if short_height == 240:
                    state = shell()['content_open']
                    request = state['request']
                    last = len(state['handlers']) - 1
                    assert 0 == state['selected'] < last
                    desk.send('key', 'End')
                    wait(lambda: shell()['content_open']['selected'] == last, 'End selects the last reader')
                    ui = wait(fitted_chooser, 'the last reader scrolls fully into view')
                    assert ui['request'] == request
                    resize(1280, 800)
                    resize(*narrow)
                    wait(lambda: any(w['id'] == window['id'] and w['active']
                                     and (w['width'], w['height']) == (window['width'], window['height'])
                                     for w in desk.state()['windows']), 'the same chooser returns to the short size')
                    ui = wait(fitted_chooser, 'the last reader stays visible after resizing the open chooser')
                    assert ui['request'] == request and shell()['content_open']['selected'] == last
                    desk.send('key', 'Home')
                    wait(lambda: shell()['content_open']['selected'] == 0, 'Home returns to the original reader')
                    ui = wait(fitted_chooser, 'the original reader and footer fit again')
                    assert ui['request'] == request
                    record('the original chooser keeps its request, reader navigation and footer across resizing')
                cancel(window, ui)
                assert not desk.window(DOCUMENTS['APP'])
                record('a focused filename result stays visible and opens a chooser for the original file')
                resize(1280, 800)
            else:
                desk.click(window, ui['open'])
                reader = wait(lambda: w if opened(w := desk.window(DOCUMENTS['APP'])) else None,
                              'the confirmed short-output selection opens in the original reader')
                assert reader['title'] == sentence
                record('a focused document text result stays visible and confirms the original content')
        return

    query('? roster')
    state = matches(document.name, 'Roster download.txt', 'Roster desktop.txt')
    assert state['filtered_catalog'][0]['detail'] in ('Desktop', 'Documents/Project', 'Downloads')
    assert state['file_search']['worker_pid'] > 0
    assert not shell()['content_open']['request'] and not desk.window(DOCUMENTS['APP'])
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'real result delegate geometry')
    time.sleep(.15)  # Allow the composed frame to catch up to the model and geometry.
    shot('file-search')
    record('three configured locations index Unicode names while excluding hidden, unreadable, linked and out-of-scope entries')

    restricted.chmod(0o700)
    matches(document.name, 'Roster download.txt', 'Roster desktop.txt', 'Roster restricted.txt')
    restricted.chmod(0)
    matches(document.name, 'Roster download.txt', 'Roster desktop.txt')
    record('permission changes add and withdraw a subtree while the same search is open')

    download = home/'Downloads/Roster download.txt'
    download.unlink()
    matches(document.name, 'Roster desktop.txt')
    old = document.parent
    moved = home/'Downloads/Renamed'
    old.rename(moved)
    document = moved/document.name
    matches(document.name, 'Roster desktop.txt')
    wait(lambda: any(row['name'] == document.name and row['detail'] == 'Downloads/Renamed'
                     for row in shell()['filtered_catalog']), 'move retires original path')
    child = moved/'Roster additional.txt'
    child.touch()
    matches(document.name, 'Roster desktop.txt', child.name)
    record('create, move and delete update the current query with the new directory and retire old rows')

    query('? additional')
    matches(child.name)
    desk.send('keydown', 'Return')
    child.unlink()
    matches()
    desk.send('keyup', 'Return')
    assert shell()['catalog_popup_visible'] and not shell()['content_open']['request']
    record('deleting a result during the original keypress prevents selection on release')

    query('? cafe')
    state = matches(document.name)
    pid = state['file_search']['worker_pid']
    desk.send('key', 'Escape')
    wait(lambda: (not shell()['catalog_popup_visible'] and not shell()['filtered_catalog']
                  and not Path(f'/proc/{pid}').exists()), 'Escape cancels and reaps the index')
    record('Escape closes the Launcher, clears file results and reaps the original worker')

    query('? cafe')
    matches(document.name)
    desk.send('key', 'Return')
    window, ui = chooser(document, DOCUMENTS['DESKTOP'])
    assert not desk.window(DOCUMENTS['APP'])
    cancel(window, ui)
    assert not desk.window(DOCUMENTS['APP'])
    record('Return opens a confirmation for the exact file and Cancel leaves the handler unstarted')

    query('? cafe')
    matches(document.name)
    desk.send('key', 'Return')
    window, ui = chooser(document, DOCUMENTS['DESKTOP'])
    displaced = document.with_suffix('.saved')
    document.rename(displaced)
    document.write_text('replacement under the original name\n')
    desk.click(window, ui['open'])
    wait(lambda: 'changed' in shell()['content_open']['message'], 'Open rejects a different inode at the chosen path')
    assert not desk.window(DOCUMENTS['APP'])
    cancel(window, ui)
    displaced.replace(document)
    record('replacing a file before confirmation rejects the replacement')

    query('? cafe')
    matches(document.name)
    box = wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'selected file geometry')
    desk.click(dock(), box)
    window, ui = chooser(document, DOCUMENTS['DESKTOP'])
    desk.click(window, ui['open'])
    reader = wait(lambda: window if opened(window := desk.window(DOCUMENTS['APP'])) else None,
                  'real document application takes focus after confirmation closes')
    assert reader['title'] == document.read_text().strip()
    record('pointer selection and explicit Open deliver the original file to the actual registered handler')

    query('? renamed')
    wait(lambda: any(row['name'] == moved.name for row in shell()['filtered_catalog']), 'renamed folder result')
    desk.send('key', 'Return')
    window, ui = chooser(moved, FOLDER_HANDLER)
    desk.click(window, ui['open'])
    wait(lambda: opened(desk.window('org.luma.Files')), 'real Files takes focus after confirmation closes')
    wait(lambda: SESSION['read'](desk.run/'files-state.json').get('path') == str(moved), 'exact folder loaded in Files')
    record('a folder result opens the exact directory through the existing Files handler')

    query('? roster')
    state = matches(document.name, 'Roster desktop.txt')
    pid = state['file_search']['worker_pid']
    query('org.luma.Settings.desktop')
    wait(lambda: not Path(f'/proc/{pid}').exists() and [row['desktop_id'] for row in shell()['filtered_catalog']]
         == ['org.luma.Settings.desktop'], 'ordinary catalog query replaces file search and its worker')
    record('switching search modes reaps the index and preserves ordinary application matches')

    primary = moved/'Agenda.txt'
    sentence = 'Luma entry with SIGNAL CAFE\u0301 ATLAS inside the document'
    primary.write_text(sentence+'\n')
    late = moved/'Appendix.TXT'
    late.write_text('x' * 62000 + '\n' + sentence)
    lookalike = moved/'signal cafe atlas.txt'
    lookalike.write_text('unrelated text')
    (moved/'Oversized.txt').write_text(sentence + '\n' + 'x' * 65536)
    (moved/'Binary.txt').write_bytes(sentence.encode() + b'\x00\xff')
    (moved/'Invalid encoding.txt').write_bytes(sentence.encode() + b'\xf0\x80')
    (moved/'.Hidden.txt').write_text(sentence)
    outside = home/'Outside.txt'
    outside.write_text(sentence)
    (moved/'Linked.txt').symlink_to(outside)
    private = moved/'Private/Confidential.txt'
    (moved/'Private').chmod(0o700)
    private.write_text(sentence)
    (moved/'Private').chmod(0)

    query('? signal cafe atlas')
    state = matches(lookalike.name)
    names_pid = state['file_search']['worker_pid']
    desk.send('key', 'Home')
    desk.send('type', '--clearmodifiers', '--', '?')
    state = matches(primary.name, late.name)
    assert state['file_search']['contents'] and state['file_search']['limited']
    assert not Path(f'/proc/{names_pid}').exists()
    assert state['catalog_query'] == '??'
    assert 'inside the document' not in (desk.run/'shell-state.json').read_text()
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'rendered content result geometry')
    time.sleep(.15)
    shot('content-search')
    record('body-only search normalizes UTF-8 and finds matches near EOF within limits while excluding inaccessible, binary and oversized documents')

    private.parent.chmod(0o700)
    matches(primary.name, late.name, private.name)
    private.parent.chmod(0)
    matches(primary.name, late.name)
    late.unlink()
    matches(primary.name)
    moved_primary = home/'Documents/Meeting agenda.txt'
    primary.rename(moved_primary)
    matches(moved_primary.name)
    wait(lambda: shell()['filtered_catalog'][0]['detail'] == 'Documents', 'content move rebinds the original path')
    record('the open body query follows permission changes, deletion and cross-directory renames')

    desk.send('keydown', 'Return')
    before = moved_primary.stat()
    moved_primary.write_text('y' * before.st_size)
    os.utime(moved_primary, ns=(before.st_atime_ns, before.st_mtime_ns))
    matches()
    desk.send('keyup', 'Return')
    assert not shell()['content_open']['request']
    moved_primary.write_text(sentence)
    matches(moved_primary.name)
    record('an in-place edit invalidates body hits and their original keypress even when size and mtime match')

    desk.send('key', 'Return')
    window, ui = chooser(moved_primary, DOCUMENTS['DESKTOP'])
    desk.click(window, ui['open'])
    wait(lambda: any(row['app_id'] == DOCUMENTS['APP'] and row['title'] == sentence and opened(row)
                     for row in desk.state()['windows']), 'opened the exact result from a body query')
    record('content results use the same explicit Open With path and open the original document')

    query('?? signal cafe atlas')
    state = matches(moved_primary.name)
    contents_pid = state['file_search']['worker_pid']
    desk.send('key', 'Home', 'Right', 'BackSpace')
    wait(lambda: shell()['catalog_query'] == '? signal cafe atlas', 'back to name mode in the same popup')
    state = matches(lookalike.name)
    assert not state['file_search']['contents'] and not Path(f'/proc/{contents_pid}').exists()
    record('leaving body mode destroys the text index and returns to filename matching')

    text = 'UTF fixture 中文 CAFE\u0301 VIOLET RIDGE\r\n'
    little = text.encode('utf-16-le')
    big = text.encode('utf-16-be')
    encoded = {
        'Little endian.txt': BOM_UTF16_LE + little,
        'Big endian.csv': BOM_UTF16_BE + big,
        'UTF-8 signature.txt': text.encode('utf-8-sig'),
        'Malformed surrogate.txt': BOM_UTF16_LE + little + b'\x00\xd8',
        'Odd byte count.txt': BOM_UTF16_BE + big + b'\x01',
        'Embedded control.txt': BOM_UTF16_BE + big + b'\x00\x00',
        'Oversized UTF-16.txt': BOM_UTF16_LE + little + b'x\x00' * 32768,
        'Without signature.txt': little,
    }
    for name, data in encoded.items():
        (moved/name).write_bytes(data)
    query('?? cafe violet ridge')
    matches('Little endian.txt', 'Big endian.csv', 'UTF-8 signature.txt')
    (moved/'Little endian.txt').write_bytes(BOM_UTF16_LE + 'Changed text'.encode('utf-16-le'))
    matches('Big endian.csv', 'UTF-8 signature.txt')
    record('BOM-marked UTF-16 searches in both byte orders, updates live, and excludes malformed or binary input')
    private.parent.chmod(0o700)


def exercise_compact(desk, profile, document, record, result):
    identities = []
    for index in range(16):
        identity = f'org.example.CompactChooser{index:02}.desktop'
        install_fixture_entry(profile/'data', identity, f'Compact Reader {index:02}', ['/bin/true'],
                              visible=True, file_argument=True, mime_types=['text/plain'])
        identities.append(identity)
    ids = ';'.join(identities+[DOCUMENTS['DESKTOP']])+';'
    (profile/'config/mimeapps.list').write_text('[Default Applications]\ntext/plain='+identities[0]
                                              +';\n[Added Associations]\ntext/plain='+ids+'\n')

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def panel(role):
        return next((window for window in desk.state()['windows'] if window.get('shell_panel') == role
                     and window['visible'] and window['buffer']), None)

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: len(outputs := desk.state()['outputs']) == 2
             and (outputs[0]['width'], outputs[0]['height']) == (width//2, height)
             and (tray := panel('dock')) and tray['buffer']['width'] == bottom_dock_width(desk.state(), width // 2)
             and shell().get('top_panel', {}).get('width') == width//2,
             'the primary output and Dock have settled')

    def open_chooser():
        desk.click(panel('dock'), shell()['switcher_ui']['buttons']['launcher'])
        wait(lambda: shell()['switcher_ui']['catalog_actions']['search_focused'], 'the real file-search keyboard entry')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', '? cafe')
        wait(lambda: [row['name'] for row in shell()['filtered_catalog']] == [document.name], 'the real file is found')
        desk.send('key', 'Return')

        def ready():
            state = shell()['content_open']
            ui = state['ui']
            if (state['request'] and state['files'] == str(document) and state['request'] == ui.get('request')
                    and ui.get('open', {}).get('enabled') and ui.get('list_focused')
                    and {row['desktop_id'] for row in state['handlers']} >= set(identities+[DOCUMENTS['DESKTOP']])):
                return state

        selection = wait(ready, 'the original file has the complete handler list')
        view = wait(lambda: w if (w := panel('content_dialog')) and w['active'] else None,
                    'the chooser owns actual keyboard focus')
        return view, selection

    def fitted(view, box):
        return (0 <= box['x'] < box['x']+box['width'] <= view['width']
                and 0 <= box['y'] < box['y']+box['height'] <= view['height'])

    def content_fit(view, minimum_rows):
        ui = shell()['content_open']['ui']
        buttons = {name: ui[name] for name in ('defaults', 'cancel', 'open')}
        rows = [box for box in ui['handlers'] if box['in_view']]
        if (ui['request'] == request and ui['list_focused'] and buttons['open']['enabled']
                and len(rows) >= minimum_rows and any(box['index'] == 0 for box in rows)
                and all(fitted(view, box) for box in [*rows, *buttons.values()])
                and max(box['y']+box['height'] for box in rows) <= min(box['y'] for box in buttons.values())
                and all(buttons[left]['x']+buttons[left]['width'] <= buttons[right]['x']
                        for left, right in (('defaults', 'cancel'), ('cancel', 'open')))):
            return buttons, len(rows)

    def geometry(view):
        return {key: view[key] for key in ('x', 'y', 'width', 'height', 'buffer')}

    def window_fit(width, height):
        window = panel('content_dialog')
        dock = panel('dock')
        if (window and dock and window['active'] and 0 <= window['x'] < window['x']+window['width'] <= width
                and shell()['top_panel']['height'] <= window['y'] < window['y']+window['height'] <= dock['y'] <= height):
            return window

    resize(1280, 800)
    note = desk.open_app('Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    opening, selection = open_chooser()
    request = selection['request']
    # Height follows the wrapped file path and the current theme. Compare to
    # this opening after all seven ordinary rows and the footer are visible.
    original = wait(lambda: window if (window := window_fit(640, 800)) and window['width'] == 600
                    and content_fit(window, 7) else None, 'the ordinary chooser fits above the Dock')
    assert original['id'] == opening['id']
    ordinary_size = original['width'], original['height']
    resize(640, 480)
    view = wait(lambda: window_fit(320, 480), 'the active dialog fits the primary output')
    buttons, rows = wait(lambda: content_fit(view, 1), 'a list row and the footer controls fit the visible dialog')
    evidence = result['compact'] = {'original': geometry(original), 'window': geometry(view),
                                    'buttons': buttons, 'visible_rows': rows}
    assert original['id'] == view['id'] and shell()['content_open']['request'] == request
    record('the same open file dialog and all three footer buttons fit after shrinking the output')

    resize(1280, 800)
    expanded = wait(lambda: window if (window := window_fit(640, 800)) and
                    (window['width'], window['height']) == ordinary_size else None,
                    'the same dialog regains its ordinary size')
    evidence['restored_buttons'], evidence['restored_rows'] = wait(
        lambda: content_fit(expanded, 7), 'the ordinary list and footer are fully restored')
    evidence['restored'] = geometry(expanded)
    assert expanded['id'] == original['id'] and shell()['content_open']['request'] == request
    record('the original file request survives restoring the larger output')

    resize(640, 480)
    view = wait(lambda: window_fit(320, 480), 'the original chooser again fits the compact output')
    buttons, _ = wait(lambda: content_fit(view, 1), 'the compact footer has settled')
    desk.click(view, buttons['cancel'])
    wait(lambda: not panel('content_dialog') and desk.window('org.luma.Probe')['active'],
         'the pointer Cancel returns to the original Notes')
    assert desk.window('org.luma.Probe')['id'] == note['id'] and not desk.window(DOCUMENTS['APP'])
    record('the visible Cancel returns to the original application')

    view, selection = open_chooser()
    target = next(index for index, entry in enumerate(selection['handlers']) if entry['desktop_id'] == DOCUMENTS['DESKTOP'])
    assert target >= len(identities) and selection['selected'] == 0
    desk.send('key', 'Page_Down')
    page = wait(lambda: row if 0 < (row := shell()['content_open']['selected']) < target else None,
                'Page Down advances by the visible rows')
    for key, expected in (('Page_Up', 0), ('End', len(selection['handlers'])-1), ('Home', 0)):
        desk.send('key', key)
        wait(lambda: shell()['content_open']['selected'] == expected, f'{key} reaches the expected row')
    evidence['page_step'] = page
    record('paging and edge shortcuts select the correct application rows')

    for index in range(target):
        desk.send('key', 'Down')
        wait(lambda: shell()['content_open']['selected'] == index+1, 'actual keyboard selection advances')

    def visible_handler():
        ui = shell()['content_open']['ui']
        rows = [entry for entry in ui['handlers'] if entry['in_view']]
        evidence['visible_handler_indices'] = [entry['index'] for entry in rows]
        return next((entry for entry in rows if entry['index'] == target and fitted(view, entry)), None)

    handler = wait(visible_handler, 'the last fixture handler scrolls completely into the dialog viewport')
    assert shell()['content_open']['request'] != request
    evidence['selected_handler'] = handler

    def confirmation_ready():
        state = shell()['content_open']
        ui = state['ui']
        evidence['confirmation_ready'] = {'list_focused': ui['list_focused'], 'busy': state['busy'],
                                          'open_enabled': ui['open']['enabled']}
        return ui['open']['enabled'] and not state['busy'] and ui['list_focused']

    wait(confirmation_ready, 'the selected handler and native list focus are ready for confirmation')
    desk.send('key', 'Return')

    def confirmation_focused():
        state = shell()['content_open']
        ui = state['ui']
        evidence['after_enter'] = dict(index=state['selected'], focused=ui['open']['focused'])
        return ui if state['selected'] == target and ui['open']['focused'] else None

    ui = wait(confirmation_focused, 'the selected file moves focus to the actual confirmation')
    assert not desk.window(DOCUMENTS['APP'])
    assert ui['defaults']['enabled'] and fitted(view, ui['defaults'])
    if not desk.remote:
        shot = desk.run/'compact-open-with.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        evidence['screenshot'] = str(shot.relative_to(ROOT))
    desk.click(view, ui['defaults'])
    saved = wait(lambda: state if (state := shell()['content_open'])['defaults']['message'] == 'Default application saved.'
                 and state['handlers'][target]['default'] and state['ui']['open']['enabled'] else None,
                 'the real compact Set As Default button saves only the original chosen application')
    assert saved['handlers'][saved['selected']]['desktop_id'] == DOCUMENTS['DESKTOP']
    preferences = configparser.ConfigParser(interpolation=None)
    preferences.read(profile/'config/mimeapps.list')
    defaults = preferences['Default Applications']['text/plain'].strip(';').split(';')
    assert defaults == [DOCUMENTS['DESKTOP'], identities[0]], defaults
    evidence['saved_defaults'] = defaults
    record('the compact default-application button saves the chosen handler without launching it')
    assert not desk.window(DOCUMENTS['APP'])
    desk.click(view, saved['ui']['open'])
    opened = wait(lambda: w if (w := desk.window(DOCUMENTS['APP'])) and w['active'] else None,
                  'the chosen last handler reads the original document')
    assert opened['title'] == document.read_text().strip()
    record('the scrolled handler and explicit Open deliver the original file')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--compact', action='store_true')
    modes.add_argument('--short-results', action='store_true')
    parser.add_argument('--short-height', type=int, choices=(240, 280),
                        help='native output height for --short-results (default: 280)')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.short_height is not None and not args.short_results:
        parser.error('--short-height requires --short-results')
    short_height = args.short_height or 280
    base = ROOT/'.local/verification'/f'file-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(parents=True, mode=0o700)
    project = home/'Documents/Project'
    project.mkdir(parents=True)
    (home/'Desktop').mkdir()
    (home/'Downloads').mkdir()
    document_name = 'Café 中文 Roster for the summer team.txt' if short_height == 240 else 'Café 中文 Roster.txt'
    document = project/document_name
    document.write_text('Luma file search opened original content\n')
    (home/'Downloads/Roster download.txt').touch()
    (home/'Desktop/Roster desktop.txt').touch()
    (home/'Roster outside.txt').touch()
    (project/'.Roster hidden.txt').touch()
    (project/'Roster symlink.txt').symlink_to(home/'Roster outside.txt')
    (project/'Roster symlink directory').symlink_to(home, target_is_directory=True)
    restricted = project/'Private'
    restricted.mkdir()
    (restricted/'Roster restricted.txt').touch()
    restricted.chmod(0)
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-file-search.py', 'scripts/file_search_worker.py', 'shell/file_search.py',
               'shell/Shell.qml', 'shell/ContentOpenWindow.qml', 'shell/main.py', 'shell/launch_owners.py', 'shell/content_open.py',
               'scripts/content_open_worker.py', 'scripts/application_content.py')
    result = dict(passed=False, remote=args.remote_input, checks=[], compact=None,
                  short_results={'output': [640, 480] if args.remote_input else [320, short_height]}
                  if args.short_results else None, source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        flags = ('--profile', bundle['profile'] if bundle else args.profile)
        if args.compact:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        with launch(run, home, profile, demo=False, remote=args.remote_input,
                    extra_args=flags) as (proc, session):
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            result['compositor_sha256'] = session['compositor_build']['sha256']
            DOCUMENTS['install_reader'](base, profile)
            if short_height == 240:
                install_fixture_entry(profile/'data', 'org.example.ShortChooser.desktop', 'Short Output Test Reader',
                                      ['/bin/true'], visible=True, file_argument=True, mime_types=['text/plain'])
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.compact:
                        exercise_compact(desk, profile, document, record, result)
                    else:
                        exercise(desk, home, document, restricted, record,
                                 short_results=result['short_results'], short_height=short_height)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the isolated session shuts down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        if restricted.exists():
            restricted.chmod(0o700)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
