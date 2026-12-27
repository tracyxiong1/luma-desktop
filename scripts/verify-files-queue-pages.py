#!/usr/bin/env python3
"""Verify Files task list reflow and Queue Details over the 4096-item batch limit."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import time
import traceback
import uuid

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
REOPEN = runpy.run_path(str(ROOT/'scripts/verify-files-queue-reopen.py'))
HELPERS, FILES, STATE = REOPEN['HELPERS'], REOPEN['FILES'], REOPEN['state']
ITEMS = 4096
PAGE = 64
REVIEW_POSITIONS = tuple(7 + 61 * index for index in range(PAGE + 1))


def fixture(profile, home, task_list_reflow=False, *, review_filter=False):
    environment = dict(os.environ, HOME=str(home), **profile.environment())
    with REOPEN['request'](environment, 'queue_history') as worker:
        events = [json.loads(line) for line in worker.stdout]
        assert worker.wait(timeout=5) == 0 and events[-1]['event'] == 'batches'
    database = profile.path/'state/luma/file-queue/queue.sqlite3'
    batch_id = str(uuid.uuid4())
    old_source = home.joinpath(*('source-segment-'+'x'*120 for _ in range(11)))
    old_destination = home.joinpath(*('destination-segment-'+'y'*120 for _ in range(11)))
    created = time.time_ns()
    retry_batch = None
    with sqlite3.connect(database) as db:
        db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                   (batch_id, created, 'copy', 'cancelled'))
        # Write historical metadata with realistic long path lengths. Paging
        # neither performs file I/O on these paths nor modifies the old batch.
        rows = (
            (str(uuid.uuid4()), batch_id, index,
             json.dumps(dict(source=str(old_source/f'item-{index:04d}'),
                             destination=str(old_destination/f'item-{index:04d}'))), 'cancelled')
            for index in range(ITEMS)
        )
        db.executemany('INSERT INTO items(id,batch,position,request,state) VALUES(?,?,?,?,?)', rows)
        if review_filter:
            db.executemany('UPDATE items SET state=? WHERE batch=? AND position=?',
                           [('failed' if index % 2 == 0 else 'needs_attention', batch_id, position)
                            for index, position in enumerate(REVIEW_POSITIONS)])
            retry_batch = str(uuid.uuid4())
            origin, request = db.execute('SELECT id,request FROM items WHERE batch=? AND position=?',
                                         (batch_id, REVIEW_POSITIONS[-1])).fetchone()
            db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                       (retry_batch, created-1, 'copy', 'completed'))
            db.execute('INSERT INTO items(id,batch,position,request,state) VALUES(?,?,?,?,?)',
                       (str(uuid.uuid4()), retry_batch, 0, request, 'completed'))
            db.execute('INSERT INTO retries(item,batch) VALUES(?,?)', (origin, retry_batch))
        if task_list_reflow:
            for index in range(12):
                batch, item = str(uuid.uuid4()), str(uuid.uuid4())
                message = f'Copy stopped while reading {old_source / f"report-{index:02d}.txt"}.'
                db.execute('INSERT INTO batches(id,created,operation,state,message) VALUES(?,?,?,?,?)',
                           (batch, created-index-1, 'copy', 'failed', message))
                db.execute('INSERT INTO items(id,batch,position,request,state) VALUES(?,?,?,?,?)',
                           (item, batch, 0, '{}', 'failed'))
    if task_list_reflow:
        journals = profile.path/'state/luma/file-tasks'
        journals.mkdir(parents=True, exist_ok=True, mode=0o700)
        for index in range(12):
            receipt = str(uuid.uuid4())
            (journals/f'{receipt}.json').write_text(json.dumps(dict(id=receipt, operation='copy', state='failed',
                source=str(old_source/f'report-{index:02d}.txt'), destination=str(old_destination/f'report-{index:02d}.txt'))))
    return batch_id, database, retry_batch


def resize_primary(desk, width, height):
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                    str(width * 2), str(height)], env=desk.env, check=True, timeout=5)
    return wait(lambda: outputs[0] if len(outputs := desk.state()['outputs']) == 2
                and (outputs[0]['width'], outputs[0]['height']) == (width, height) else None,
                'the private primary output reaches the requested size')


def open_wide_files(desk, result):
    resize_primary(desk, 640, 800)
    original = desk.open_app('Files', FILES)

    def ready():
        state = desk.state()
        primary = state['outputs'][0]
        area = primary['work_area']
        window = next((row for row in state['windows'] if row['id'] == original['id']), None)
        if window and area:
            expected = [min(940, area['width']), min(620, area['height'])]
            actual = [window['width'], window['height']]
            result['wide_start'] = dict(work_area=area, expected=expected, actual=actual, buffer=window['buffer'])
            if ((primary['width'], primary['height']) == (640, 800)
                    and primary['configuration_id'] == primary['presented_configuration_id']
                    and window['active'] and window['visible'] and window['mapped'] and window['buffer']
                    and not window['layout_pending'] and actual == expected):
                return window

    return wait(ready, 'the original Files has presented its fitted wide startup size')


def fit_compact_primary(desk, original, result):
    width, height = 320, 480
    initial = resize_primary(desk, width, height)
    updates = []
    result['compact_resize'] = dict(initial_work_area=initial['work_area'],
                                    initial_configuration=initial['configuration_id'],
                                    initial_presented_configuration=initial['presented_configuration_id'],
                                    updates=updates)
    geometry = ('x', 'y', 'width', 'height')

    def fitted():
        state = desk.state()
        primary = state['outputs'][0]
        window = next((w for w in state['windows'] if w['id'] == original['id']), None)
        live_area = primary['work_area']
        current = dict(output={key: primary[key] for key in (*geometry, 'work_area', 'configuration_id',
                                                             'presented_configuration_id')},
                       window={key: window[key] for key in (*geometry, 'pid', 'buffer', 'active',
                                                            'visible', 'mapped', 'layout_pending')} if window else None)
        if not updates or updates[-1] != current:
            updates.append(current)
        if (len(state['outputs']) != 2 or (primary['width'], primary['height']) != (width, height)
                or primary['configuration_id'] != primary['presented_configuration_id']
                or not window or not window['mapped'] or not window['visible'] or not window['buffer']
                or window['layout_pending'] or not live_area):
            return None
        if all(window[key] == live_area[key] for key in geometry):
            return window

    return wait(fitted, 'the original Files exactly fits the currently presented 320-pixel work area')


def focus_wide_batch_results(desk, original, trace):
    def ready():
        state = desk.state()
        window = next((row for row in state['windows'] if row['id'] == original['id']), None)
        canvas = state['output_canvas']
        ui = STATE(desk.run)['ui']
        remote = desk.control.request('remote_input_status')['remote_input'] if desk.remote else None
        trace['readiness'] = dict(
            configuration=canvas['configuration_id'], presented=canvas['presented_configuration_id'],
            root_active=ui['rootActive'], window_active=bool(window and window['active']),
            pending=window['layout_pending'] if window else None,
            remote={key: remote[key] for key in ('phase', 'allows_input', 'lease_generation')} if remote else None,
        )
        return (window and window['pid'] == original['pid'] and window['active']
                and window['visible'] and window['mapped'] and window['buffer'] and not window['layout_pending']
                and (window['width'], window['height']) == (original['width'], original['height'])
                and canvas['configuration_id'] == canvas['presented_configuration_id']
                and ui['rootActive'] and ui['batchDetailsVisible'] and not ui['compactWidth']
                and (not remote or (remote['allows_input'] and remote['browser_lease'] == desk.remote.lease)))

    def focus():
        ui = STATE(desk.run)['ui']
        buttons = ui['batchDetailsNavigation']
        return dict(
            active=ui['rootActive'], item=ui['focusItem'],
            close=ui['batchDetailsClose']['focused'],
            paging=[name for name in ('first', 'previous', 'next', 'last') if buttons[name]['focused']],
        )

    wait(ready, 'the expanded Files window is presented and accepts keyboard input')
    current = focus()
    trace['focus_steps'] = [current]
    for _ in range(6):
        if current['active'] and current['item'] == 'batch-item-results':
            return
        desk.send('key', 'Tab')

        def moved():
            step = focus()
            trace['last_focus'] = step
            return step if step['active'] and step != current else None

        current = wait(moved, 'Tab moves focus within the active wide Batch Details')
        trace['focus_steps'].append(current)
    assert current['active'] and current['item'] == 'batch-item-results', trace


def seek_batch_anchor(desk, steps):
    """Wait for each real key to move the same page before choosing the resize anchor."""
    def sample():
        ui = STATE(desk.run)['ui']
        point = ui['batchDetailsReadingPosition']
        if (not point or ui['focusItem'] != 'batch-item-results'
                or ui['batchDetailsNavigation']['page'] != 1):
            return None
        return dict(y=ui['batchDetailsScroll']['y'], point=point)

    def advance(key, previous):
        step = dict(key=key, before=previous)
        steps.append(step)
        start = time.monotonic_ns()
        desk.send('key', key)

        def moved():
            current = step['observed'] = sample()
            if current and current['y'] > previous['y']:
                before, after = previous['point'], current['point']
                if (after['position'], after['inset']) > (before['position'], before['inset']):
                    return current

        current = wait(moved, f'{key} advances the focused batch results on page two')
        step['elapsed_ms'] = (time.monotonic_ns() - start) / 1e6
        return current

    current = wait(sample, 'the expanded results show a reading position')
    for _ in range(8):
        current = advance('Page_Down', current)
        if current['point']['position'] >= PAGE + 3:
            break
    for _ in range(28):
        point = current['point']
        if .42 <= point['inset'] / point['height'] <= .65:
            break
        current = advance('Down', current)
    return current['point']


def verify_task_list_reflow(desk, original, result, pane, label):
    def ui():
        return STATE(desk.run)['ui']

    def reading_position():
        return ui()[pane+'ReadingPosition']

    def focused():
        value = ui()
        return value['rootActive'] and value[pane+'Scroll']['focused']

    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessibility(desk.session, desk.run)
    try:
        wait(lambda: actor.request('retarget', pid=original['pid']), 'the original Files registers with AT-SPI')
        node = actor.node(label, 'list')
        assert actor.request('focus', path=node['path'])
        wait(focused, f'AT-SPI focuses the {pane} list')
    finally:
        actor.close()
    anchor = wait(reading_position, f'the {pane} list shows its first entry')
    for _ in range(6):
        if anchor['index'] > 0:
            break
        desk.send('key', 'Page_Down')
        anchor = wait(lambda: point if (point := reading_position()) and point != anchor else None,
                      f'Page Down advances the {pane} viewport')
    assert anchor['index'] > 0, anchor
    for _ in range(36):
        if .35 <= anchor['inset'] / anchor['height'] <= .7:
            break
        desk.send('key', 'Down')
        anchor = wait(lambda: point if (point := reading_position()) and point != anchor else None,
                      f'Down advances within the {pane} list')
    assert .35 <= anchor['inset'] / anchor['height'] <= .7, anchor
    result['before'] = anchor
    fit_compact_primary(desk, original, result)
    wait(lambda: ui()['compactWidth'] and focused(), f'the compact {pane} list keeps keyboard focus')
    result['narrow'] = wait(reading_position, f'the compact {pane} list has a readable entry')
    resize_primary(desk, 640, 800)
    wait(lambda: not ui()['compactWidth'] and focused(), f'the widened {pane} list keeps keyboard focus')
    result['wide_again'] = wait(reading_position, f'the widened {pane} list has a readable entry')


def exercise_task_lists(desk, record, result):
    original = open_wide_files(desk, result)
    desk.control_click('files-state.json', FILES, 'queueButton')
    wait(lambda: (ui := STATE(desk.run)['ui'])['queueVisible'] and len(ui['queueNavigation']['ids']) == 13,
         'the Queue shows the original batch and 12 settled batches')
    verify_task_list_reflow(desk, original, result.setdefault('queue_reading', {}),
                            'queue', 'File task queue entries')
    desk.send('key', 'Escape')
    wait(lambda: not STATE(desk.run)['ui']['queueVisible'], 'the Queue closes')
    desk.control_click('files-state.json', FILES, 'taskHistory')
    wait(lambda: (ui := STATE(desk.run)['ui'])['historyVisible'] and ui['historyCount'] == 12,
         'History shows its settled receipts')
    verify_task_list_reflow(desk, original, result.setdefault('history_reading', {}),
                            'history', 'File task receipts')
    for pane in ('queue', 'history'):
        trace = result[pane+'_reading']
        before = trace['before']
        for layout in ('narrow', 'wide_again'):
            after = trace[layout]
            assert after['id'] == before['id'], (pane, trace)
            assert abs(after['inset'] / after['height'] - before['inset'] / before['height']) < .015, (pane, trace)
        record(f'{pane.capitalize()} preserves its entry, reading position and focus through both width changes')


def exercise(desk, batch_id, database, record, result, compact):
    run = desk.run

    def inside(box, bounds):
        return all(bounds[axis] <= box[axis] < box[axis]+box[extent] <= bounds[axis]+bounds[extent]
                   for axis, extent in (('x', 'width'), ('y', 'height')))

    original = open_wide_files(desk, result) if compact else desk.open_app('Files', FILES)
    if compact:
        window = fit_compact_primary(desk, original, result)
        assert window['id'] == original['id'] and window['pid'] == original['pid']
        result['compact_window'] = {key: window[key] for key in ('x', 'y', 'width', 'height', 'buffer')}
        client = dict(x=0, y=0, width=window['width'], height=window['height'])
    elif desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: STATE(run).get('ui', {}).get('scale') == 1.5
             and not desk.window(FILES)['layout_pending'], 'the Files window fits a compact RFB output')
    ready = wait(lambda: value if (value := REOPEN['reporting'](run))
                 and (not compact or value['ui']['compactWidth']) and desk.window(FILES)['active'] else None,
                 'the actual Files window has reported the current layout and focus')
    desk.click(desk.window(FILES), ready['ui']['queueButton'])
    details = wait(lambda: REOPEN['queue_button'](run, 'details-batch-'+batch_id),
                   'the actual full batch Details button is available')
    if compact:
        view = STATE(run)['ui']
        frame, close = view['queueFrame'], view['queueClose']
        assert inside(frame, client) and inside(close, frame)
        result['queue_geometry'] = dict(frame=frame, close=close)
    desk.click(desk.window(FILES), details)
    start = wait(lambda: (value := STATE(run)) and not value['task_busy']
                 and (value['ui']['batchDetailsVisible'] or value['task_message']) and value,
                 'the worker finishes the first Details request')
    assert start['ui']['batchDetailsVisible'], start['task_message']

    def page_snapshot(number, *, scrolled_to_end=False):
        def current():
            value = STATE(run)
            ui = value['ui']
            navigation = ui.get('batchDetailsNavigation', {})
            if (not value['task_busy'] and navigation.get('page') == number
                    and ui['batchDetailsCount'] == PAGE
                    and navigation['previous']['enabled'] == (number > 0)
                    and navigation['next']['enabled'] == (number < ITEMS//PAGE-1)
                    and (not scrolled_to_end or
                         (ui['compactWidth'] and ui['batchDetailsScroll']['atEnd']))):
                return ui
        description = f'page {number + 1} is visible and its controls are ready'
        if scrolled_to_end:
            description += ' in the compact layout scrolled to the end'
        return wait(current, description)

    def page(number):
        return page_snapshot(number)['batchDetailsNavigation']

    def positions(value, start_index):
        assert value['firstPosition'] == start_index and value['lastPosition'] == start_index+PAGE-1
        assert value['pages'] == ITEMS//PAGE

    initial = page(0)
    positions(initial, 0)
    if compact:
        result['opening_pagination'] = initial
    record('the real Files dialog opens 4096 long-path items using only its first 64 rows')

    def scroll():
        return STATE(run)['ui']['batchDetailsScroll']

    for _ in range(6):
        if STATE(run)['ui']['focusItem'] == 'batch-item-results':
            break
        desk.send('key', 'Tab')
        time.sleep(.12)
    wait(lambda: STATE(run)['ui']['focusItem'] == 'batch-item-results', 'Tab reaches the batch results list')
    assert scroll()['atBeginning']
    desk.send('key', 'Down')
    first = wait(lambda: offset if (offset := scroll()['y']) > 0 else None,
                 'Down scrolls the batch results')
    desk.send('key', 'Page_Down')
    lower = wait(lambda: offset if (offset := scroll()['y']) > first else None,
                 'Page Down scrolls farther on the same page')
    desk.send('key', 'Page_Up')
    wait(lambda: scroll()['y'] < lower, 'Page Up rolls back the viewport')
    desk.send('key', 'Up')
    wait(lambda: scroll()['atBeginning'], 'Up returns to the beginning')
    desk.send('key', 'Page_Down')
    wait(lambda: scroll()['y'] > first, 'Page Down leaves the beginning again')
    desk.send('key', 'Home')
    wait(lambda: scroll()['atBeginning'], 'Home returns to the start of the same page')
    desk.send('key', 'End')
    wait(lambda: scroll()['atEnd'], 'End reaches the bottom of the current page')
    if compact:
        shot = run/'compact-results-keyboard-end.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        result['scroll_screenshot'] = str(shot.relative_to(ROOT))
    positions(page(0), 0)
    record('the read-only results scroll with Tab, arrows, Page Up, Page Down, Home and End')

    if compact:
        view = page_snapshot(0, scrolled_to_end=True)
        frame, close = view['batchDetailsFrame'], view['batchDetailsClose']
        pagination = view['batchDetailsNavigation']
        result['details_geometry'] = dict(frame=frame, close=close)
        result['compact_pagination'] = pagination
        assert inside(frame, client) and inside(close, frame)
        for name in ('controls', 'first', 'previous', 'label', 'next', 'last'):
            box = pagination[name]
            assert inside(box, frame), (name, box, frame)
        record('the Queue and Details frames, Close buttons and all pagination controls fit the compact client')
        if not desk.remote:
            shot = run/'compact-queue-pages.png'
            capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
            result['screenshot'] = str(shot.relative_to(ROOT))
        accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        actor = accessibility(desk.session, run)
        try:
            wait(lambda: actor.request('retarget', pid=window['pid']), 'the real Files registers with AT-SPI')
            results_list = actor.node('Batch item results', 'list', focused=True)
            assert 'focusable' in results_list['states']
            result['atspi_results'] = {key: results_list[key] for key in ('name', 'role', 'states')}
            record('AT-SPI exposes the focused batch results list after keyboard scrolling')
            for _ in range(5):
                if page(0)['next']['focused']:
                    break
                desk.send('key', 'Tab')
                time.sleep(.12)
            assert page(0)['next']['focused'], 'Tab reaches the enabled Next page control'
            desk.send('key', 'space')
            positions(page(1), PAGE)
            wait(lambda: scroll()['atBeginning'], 'page two opens at its first row')
            record('Tab and Space advance to the top of page two after scrolling to the end of page one')
            names = ('First page', 'Previous page', 'Next page', 'Last page')
            result['atspi_page_buttons'] = [actor.node(name, 'push button')['name'] for name in names]
        finally:
            actor.close()
        record('AT-SPI exposes the four full pagination names when the controls use symbols')

    desk.click(desk.window(FILES), page(1 if compact else 0)['last'])
    final = page(ITEMS//PAGE-1)
    positions(final, ITEMS-PAGE)
    wait(lambda: scroll()['atBeginning'], 'the last result page opens at its first row')
    assert not final['last']['enabled']
    record('Last reaches the final original item with stable position and no trailing page')

    desk.click(desk.window(FILES), final['previous'])
    previous = page(ITEMS//PAGE-2)
    positions(previous, ITEMS-2*PAGE)
    desk.click(desk.window(FILES), previous['next'])
    positions(page(ITEMS//PAGE-1), ITEMS-PAGE)
    record('Previous and Next preserve ordering in both directions at the end of the batch')

    if compact:
        desk.click(desk.window(FILES), page(ITEMS//PAGE-1)['first'])
        positions(page(0), 0)
        record('First returns from the final page to the original first 64 rows')

    if compact:
        desk.click(desk.window(FILES), STATE(run)['ui']['batchDetailsClose'])
    else:
        desk.send('key', 'Escape')
    wait(lambda: not STATE(run)['ui']['batchDetailsVisible'], 'closing Details dismisses its model')
    assert STATE(run)['ui']['queueVisible']
    desk.click(desk.window(FILES), wait(lambda: REOPEN['queue_button'](run, 'details-batch-'+batch_id),
                                     'the same Details action is still available'))
    positions(page(0), 0)
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT COUNT(*) FROM items WHERE batch=? AND state="cancelled"', (batch_id,)).fetchone()[0] == ITEMS
    record('reopening Details begins at page one and the durable 4096 rows are preserved')
    if compact:
        desk.click(desk.window(FILES), page(0)['next'])
        positions(page(1), PAGE)
        resize_primary(desk, 640, 800)
        expanded = wait(lambda: w if (w := desk.window(FILES)) and not w['layout_pending']
                        and (w['width'], w['height']) == (original['width'], original['height'])
                        and not STATE(run)['ui']['compactWidth'] else None,
                        'Files restores its original width while Details is open')
        assert expanded['id'] == original['id'] and expanded['pid'] == original['pid']
        wide = page(1)
        positions(wide, PAGE)
        assert wide['next']['width'] > result['compact_pagination']['next']['width']
        result['expanded_pagination'] = wide
        record('expansion preserves the open Details and restores the full-width actions on page two')

        focus_wide_batch_results(desk, original, result.setdefault('expanded_results_focus', {}))
        def reading_position():
            return STATE(run)['ui']['batchDetailsReadingPosition']

        anchor = seek_batch_anchor(desk, result.setdefault('reading_steps', []))
        assert PAGE + 3 <= anchor['position'] < 2*PAGE, anchor
        assert .42 <= anchor['inset'] / anchor['height'] <= .65, anchor
        reflow = result['reading_position'] = dict(before=anchor)

        def retained_position(label):
            point = reading_position()
            reflow[label] = point
            if not point or point['position'] != anchor['position']:
                return None
            if abs(point['inset'] / point['height'] - anchor['inset'] / anchor['height']) < .08:
                return point

        fit_compact_primary(desk, original, reflow)
        wait(lambda: (ui := STATE(run)['ui'])['compactWidth'] and ui['focusItem'] == 'batch-item-results',
             'the same results list keeps keyboard focus in the compact layout')
        positions(page(1), PAGE)
        wait(lambda: retained_position('narrow'), 'narrow results keep the relative reading position inside the item')
        resize_primary(desk, 640, 800)
        wait(lambda: (ui := STATE(run)['ui'])['focusItem'] == 'batch-item-results' and not ui['compactWidth'],
             'the results list retains focus after expanding again')
        positions(page(1), PAGE)
        wait(lambda: retained_position('expanded'), 'expansion keeps the relative reading position inside the item')
        record('both directions of reflow keep the same item, approximate reading offset and keyboard focus')

        desk.send('key', 'End')
        wait(lambda: scroll()['atEnd'], 'the wide results list scrolls to the end of page two')
        fit_compact_primary(desk, original, result.setdefault('reading_end', {}))
        wait(lambda: (ui := STATE(run)['ui'])['compactWidth']
             and ui['focusItem'] == 'batch-item-results' and ui['batchDetailsScroll']['atEnd'],
             'shrinking keeps the end anchor of the same results list')
        positions(page(1), PAGE)
        record('resizing while at the end follows the last item without moving focus')
        desk.click(desk.window(FILES), page(1)['next'])
        positions(page(2), 2*PAGE)
        wait(lambda: scroll()['atBeginning'], 'a fresh page opens from its start after the resize')
        record('a deliberate page change discards the previous reading position')


def exercise_short_dialogs(desk, batch_id, record, result, *, review_database=None):
    original = desk.open_app('Files', FILES)

    def inside(box, bounds):
        return all(bounds[axis] <= box[axis] < box[axis]+box[extent] <= bounds[axis]+bounds[extent]
                   for axis, extent in (('x', 'width'), ('y', 'height')))

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)

        def presented():
            state = desk.state()
            output = state['outputs'][0]
            window = next((row for row in state['windows'] if row['id'] == original['id']), None)
            if ((output['width'], output['height']) != (width, height) or not window or not window['buffer']
                    or window['layout_pending'] or not window['visible']):
                return None
            area = output['work_area']
            if height == 240 and (window['width'], window['height']) != (area['width'], area['height']):
                return None
            if (window['width'], window['height']) != (window['buffer']['width'], window['buffer']['height']):
                return None
            return window

        window = wait(presented, f'the original Files presents an unscaled buffer at {width}×{height}')
        assert window['pid'] == original['pid']
        return window

    ready = wait(lambda: REOPEN['reporting'](desk.run), 'the Files toolbar is ready')
    desk.click(desk.window(FILES), ready['ui']['queueButton'])
    wait(lambda: REOPEN['queue_button'](desk.run, 'details-batch-'+batch_id), 'the real batch is visible')
    short = resize(320, 240)
    client = dict(x=0, y=0, width=short['width'], height=short['height'])

    def queue_details():
        view = STATE(desk.run)['ui']
        frame = view['queueFrame']
        button = REOPEN['queue_button'](desk.run, 'details-batch-'+batch_id)
        if frame and button and inside(frame, client) and inside(view['queueClose'], frame) and inside(button, frame):
            return button

    desk.click(short, wait(queue_details, 'Queue, Close and Details fit the real short buffer'))

    def details_page(page, *, fitted):
        view = STATE(desk.run)['ui']
        navigation = view.get('batchDetailsNavigation', {})
        if navigation.get('page') != page or view['batchDetailsCount'] != PAGE:
            return None
        if fitted:
            frame = view['batchDetailsFrame']
            if (not inside(frame, client) or not inside(view['batchDetailsClose'], frame)
                    or not all(inside(navigation[key], frame) for key in ('first', 'previous', 'next', 'last', 'label'))):
                return None
        return view

    first = wait(lambda: details_page(0, fitted=True), 'Details pagination and Close fit at 320×240')
    assert first['batchDetailsNavigation']['firstPosition'] == 0
    screenshot = desk.run/'short-batch-results.png'
    capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
    result['short_task_dialogs'] = dict(window={key: short[key] for key in ('id', 'pid', 'width', 'height', 'buffer')},
                                        details=first['batchDetailsFrame'], navigation=first['batchDetailsNavigation'],
                                        screenshot=str(screenshot.relative_to(ROOT)))

    def focus():
        view = STATE(desk.run)['ui']
        navigation = view['batchDetailsNavigation']
        return (view['batchDetailsScroll']['focused'], view['batchDetailsClose']['focused'],
                bool(view.get('batchResultFilter', {}).get('button', {}).get('focused')),
                bool(view.get('batchResultFilter', {}).get('search', {}).get('focused')),
                *(navigation[key]['focused'] for key in ('first', 'previous', 'next', 'last')))

    for _ in range(7):
        before = focus()
        if before[0]:
            break
        desk.send('key', 'Tab')
        wait(lambda: focus() != before, 'Tab advances focus in short Details')
    assert focus()[0]
    desk.send('key', 'Page_Down')
    wait(lambda: STATE(desk.run)['ui']['batchDetailsScroll']['y'] > 0, 'the keyboard scrolls the short results list')
    desk.click(desk.window(FILES), first['batchDetailsNavigation']['next'])
    second = wait(lambda: details_page(1, fitted=True), 'the real Next button opens page two')
    assert second['batchDetailsNavigation']['firstPosition'] == PAGE
    record('unscaled Queue and Details support keyboard scrolling and can open the next 64 results')

    resize(960, 720)
    expanded = wait(lambda: details_page(1, fitted=False), 'the open Details keeps its page on the expanded output')
    assert expanded['batchDetailsNavigation']['firstPosition'] == PAGE
    resize(320, 240)
    tiny = wait(lambda: details_page(1, fitted=True), 'the same batch stays on page two after shrinking again')
    assert tiny['batchDetailsNavigation']['firstPosition'] == PAGE
    if review_database is not None:
        def filtered(active, count, matches):
            ui = STATE(desk.run)['ui']
            options = ui.get('batchResultFilter') or {}
            if (options.get('ready') and not options['editing'] and options['reviewOnly'] == active and options['matches'] == matches
                    and inside(options['button'], ui['batchDetailsFrame'])
                    and inside(ui['batchDetailsClose'], ui['batchDetailsFrame']) and ui['batchDetailsCount'] == count):
                if not count or (options['viewport']['height'] >= 20 and inside(options['viewport'], ui['batchDetailsFrame'])):
                    return ui

        desk.click(desk.window(FILES), tiny['batchResultFilter']['button'])
        matched = wait(lambda: filtered(True, PAGE, PAGE+1), 'the actual filter finds 65 sparse review items')
        nav = matched['batchDetailsNavigation']
        assert (nav['page'], nav['pages'], nav['firstPosition'], nav['lastPosition']) == (
            0, 2, REVIEW_POSITIONS[0], REVIEW_POSITIONS[-2])
        result['review_first_page'] = nav
        result['review_viewport'] = matched['batchResultFilter']['viewport']
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'short-batch-review.png',
                desk.session['host_window'])
        desk.click(desk.window(FILES), nav['next'])
        last = wait(lambda: filtered(True, 1, PAGE+1), 'the final filtered page contains only the last affected item')
        last_nav = last['batchDetailsNavigation']
        assert last_nav['page'] == 1 and last_nav['firstPosition'] == last_nav['lastPosition'] == REVIEW_POSITIONS[-1]
        record('review mode fits the short dialog and pages only the recorded problems with original item positions')
        desk.click(desk.window(FILES), last['batchResultFilter']['button'])
        tiny = wait(lambda: details_page(1, fitted=True) and filtered(False, PAGE, ITEMS),
                    'All items restores the original unfiltered page')
        assert tiny['batchDetailsNavigation']['firstPosition'] == PAGE

        def edit_search():
            desk.click(desk.window(FILES), tiny['batchResultFilter']['search'])

            def editor():
                ui = STATE(desk.run)['ui']
                options = ui.get('batchResultFilter') or {}
                if (options.get('editing') and options['input']['focused']
                        and all(inside(options[name], ui['batchDetailsFrame']) for name in ('input', 'search'))):
                    return options

            return wait(editor, 'the path field and Apply fit in short Details and typing is focused')

        edit_search()
        desk.send('type', '--clearmodifiers', '--', 'ITEM-39')
        desk.send('key', 'Return')
        tiny = wait(lambda: filtered(False, PAGE, 100), 'search finds 100 paths across the entire 4096-item batch')
        nav = tiny['batchDetailsNavigation']
        assert tiny['batchResultFilter']['pathQuery'] == 'ITEM-39'
        assert (nav['page'], nav['pages'], nav['firstPosition'], nav['lastPosition']) == (0, 2, 3900, 3963)
        desk.click(desk.window(FILES), nav['next'])
        tiny = wait(lambda: filtered(False, 36, 100), 'Next keeps the path query on the second search page')
        nav = tiny['batchDetailsNavigation']
        assert (nav['page'], nav['firstPosition'], nav['lastPosition']) == (1, 3964, 3999)
        desk.click(desk.window(FILES), tiny['batchResultFilter']['button'])
        tiny = wait(lambda: filtered(True, 1, 1), 'Needs review intersects the current path search')
        assert tiny['batchDetailsNavigation']['firstPosition'] == REVIEW_POSITIONS[-1]
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'short-batch-path-search.png',
                desk.session['host_window'])
        record('case-insensitive path search pages across the entire batch and intersects Needs review at 320×240')

        edit_search()
        desk.send('type', '--clearmodifiers', '--', 'no-matching-path')
        desk.send('key', 'Escape')
        tiny = wait(lambda: filtered(True, 1, 1),
                    'Escape cancels editing and leaves the current search results open')
        assert tiny['batchResultFilter']['pathQuery'] == 'ITEM-39'
        editor = edit_search()
        desk.send('type', '--clearmodifiers', '--', 'no-matching-path')
        desk.click(desk.window(FILES), editor['search'])
        tiny = wait(lambda: filtered(True, 0, 0), 'an unmatched search leaves a usable Details dialog open')
        assert tiny['batchResultFilter']['pathQuery'] == 'no-matching-path'
        edit_search()
        desk.send('key', 'BackSpace', 'Return')
        tiny = wait(lambda: filtered(True, PAGE, PAGE+1), 'clearing the search preserves Needs review')
        desk.click(desk.window(FILES), tiny['batchResultFilter']['button'])
        tiny = wait(lambda: filtered(False, PAGE, ITEMS), 'All items displays the full batch after clearing search')
        record('cancel, no matches and clearing the query keep the short batch dialog usable')
        with sqlite3.connect(review_database) as db:
            db.execute("UPDATE items SET state='recovered' WHERE batch=? AND state IN ('failed','needs_attention')", (batch_id,))
        desk.click(desk.window(FILES), tiny['batchResultFilter']['button'])
        tiny = wait(lambda: filtered(True, 0, 0), 'the reviewed batch stays visible with an empty result list')
        assert not tiny['batchDetailsNavigation']
        record('the filter restores the prior full page and keeps a usable Details dialog when there are no review items')
    desk.click(desk.window(FILES), tiny['batchDetailsClose'])
    wait(lambda: not STATE(desk.run)['ui']['batchDetailsVisible'] and STATE(desk.run)['ui']['queueVisible'],
         'clicking the short Close button returns to Queue')
    wait(queue_details, 'the original Queue still fits after closing Details')
    desk.click(desk.window(FILES), STATE(desk.run)['ui']['queueClose'])
    wait(lambda: not STATE(desk.run)['ui']['queueVisible'], 'the original Files closes the short Queue by pointer')
    record('open Details preserves its page through both resizes and both short dialogs close by pointer')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument('--compact-primary', action='store_true')
    layout.add_argument('--short-output', action='store_true', help='verify the actual task dialogs at 320×240')
    parser.add_argument('--task-list-reflow', action='store_true',
                        help='exercise Queue and History reflow on a compact primary output')
    parser.add_argument('--review-filter', action='store_true', help='exercise the review filter in the short Details dialog')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.task_list_reflow and not args.compact_primary:
        parser.error('--task-list-reflow requires --compact-primary')
    if args.review_filter and not args.short_output:
        parser.error('--review-filter requires --short-output')
    base = ROOT/'.local/verification'/f'files-queue-pages-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(mode=0o700, parents=True)
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    original_refs = [path_identity(path) for path in refs]
    app_sources = ('files/file_queue.py', 'files/task_worker.py', 'files/tasks.py', 'files/Files.qml',
                   'files/TaskResultsView.qml')
    sources = (*app_sources, 'scripts/verify-files-queue-pages.py', 'scripts/verify-files-queue-reopen.py',
               'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py')
    result = dict(passed=False, remote_input=args.remote_input, compact_primary=args.compact_primary,
                  short_output=args.short_output,
                  review_filter=args.review_filter,
                  task_list_reflow=args.task_list_reflow,
                  checks=[], item_count=ITEMS,
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, HELPERS.launch
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle, launch = HELPERS.installed_launch(store, name)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            for source in app_sources:
                result['source_sha256'][source] = hashlib.sha256((product/source).read_bytes()).hexdigest()
        profile = SessionProfile(base/'profile')
        try:
            batch_id, database, retry_batch = fixture(profile, home, args.task_list_reflow, review_filter=args.review_filter)
        finally:
            profile.close()
        reply_sizes = []
        for page in (0, ITEMS//PAGE-1):
            with REOPEN['request'](dict(os.environ, HOME=str(home), **profile.environment()),
                                  'batch_details', target_id=batch_id, page=page) as worker:
                line = worker.stdout.readline()
                response = json.loads(line)
                assert response['event'] == 'batch_details' and response['batch']['page'] == page
                assert len(response['batch']['items']) == PAGE and len(line) < 256 * 1024
                assert worker.stdout.read() and worker.wait(timeout=5) == 0
                reply_sizes.append(len(line))
        result['details_reply_bytes'] = reply_sizes
        record('both end pages fit below 256 KiB in the actual worker replies')
        if args.review_filter:
            for page, expected in ((0, REVIEW_POSITIONS[:PAGE]), (1, REVIEW_POSITIONS[PAGE:])):
                with REOPEN['request'](dict(os.environ, HOME=str(home), **profile.environment()),
                                      'batch_details', target_id=batch_id, page=page, review_only=True) as worker:
                    data = json.loads(worker.stdout.readline())['batch']
                    assert worker.wait(timeout=5) == 0
                assert (data['page'], data['pages'], data['matches']) == (page, 2, PAGE+1)
                assert tuple(item['position'] for item in data['items']) == expected
                assert all(item['state'] in ('failed', 'needs_attention') for item in data['items'])
            record('the real worker filters before pagination and retains both failure and recovery states')
            with REOPEN['request'](dict(os.environ, HOME=str(home), **profile.environment()),
                                  'batch_details', target_id=retry_batch, page=0) as worker:
                linked = json.loads(worker.stdout.readline())['batch']
                assert worker.wait(timeout=5) == 0
            assert linked['retry_origin'] == {'batch': batch_id, 'page': REVIEW_POSITIONS[-1] // PAGE}
            for review_only, page in ((False, REVIEW_POSITIONS[-1] // PAGE), (True, 1)):
                with REOPEN['request'](dict(os.environ, HOME=str(home), **profile.environment()),
                                      'batch_details', target_id=batch_id, page=0, review_only=review_only,
                                      reveal_item=linked['retry_of']) as worker:
                    located = json.loads(worker.stdout.readline())['batch']
                    assert worker.wait(timeout=5) == 0
                assert (located['review_only'], located['page']) == (review_only, page)
                assert any(item['id'] == linked['retry_of'] for item in located['items'])
            record('the worker resolves a persisted retry to the current original item page in both views')
            for query, expected in (('ItEm-39', 'ItEm-39'), ('item-00', '')):
                with REOPEN['request'](dict(os.environ, HOME=str(home), **profile.environment()),
                                      'batch_details', target_id=batch_id, page=0, review_only=True,
                                      path_query=query, reveal_item=linked['retry_of']) as worker:
                    data = json.loads(worker.stdout.readline())['batch']
                    assert worker.wait(timeout=5) == 0
                assert data['path_query'] == expected and data['review_only']
                assert any(item['id'] == linked['retry_of'] for item in data['items'])
            record('the worker preserves a matching search when returning to the original item and clears an excluding search')
        run = base/'session'
        flags = ('--profile', 'release')
        extra_env = {}
        if args.compact_primary:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
            extra_env['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        with launch(run, home, profile.path, demo=False, remote=args.remote_input,
                    extra_env=extra_env, extra_args=flags) as (_, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                release_checks['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    if args.task_list_reflow:
                        exercise_task_lists(desk, record, result)
                    elif args.short_output:
                        exercise_short_dialogs(desk, batch_id, record, result,
                                               review_database=database if args.review_filter else None)
                    else:
                        exercise(desk, batch_id, database, record, result, args.compact_primary)
                    if bundle:
                        release_checks['verify_qt'](desk.window(FILES)['pid'], product, 'files/main.py')
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in refs] == original_refs
        if bundle:
            result['sealed_after_run'] = releases.validate(name) == (product, bundle)
            assert result['sealed_after_run']
        record('the private session closes and leaves the reference display intact')
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
