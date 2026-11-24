#!/usr/bin/env python3
"""Verify the live Queue Details window over the full 4096-item batch limit."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import time
import traceback
import uuid

from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
REOPEN = runpy.run_path(str(ROOT/'scripts/verify-files-queue-reopen.py'))
HELPERS, FILES, STATE = REOPEN['HELPERS'], REOPEN['FILES'], REOPEN['state']
ITEMS = 4096
PAGE = 64


def fixture(profile, home):
    environment = dict(os.environ, HOME=str(home), **profile.environment())
    with REOPEN['request'](environment, 'queue_history') as worker:
        events = [json.loads(line) for line in worker.stdout]
        assert worker.wait(timeout=5) == 0 and events[-1]['event'] == 'batches'
    database = profile.path/'state/luma/file-queue/queue.sqlite3'
    batch_id = str(uuid.uuid4())
    old_source = home.joinpath(*('source-segment-'+'x'*120 for _ in range(11)))
    old_destination = home.joinpath(*('destination-segment-'+'y'*120 for _ in range(11)))
    with sqlite3.connect(database) as db:
        db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                   (batch_id, time.time_ns(), 'copy', 'cancelled'))
        # Write historical metadata with realistic long path lengths. Paging
        # neither performs file I/O on these paths nor modifies the old batch.
        rows = (
            (str(uuid.uuid4()), batch_id, index,
             json.dumps(dict(source=str(old_source/f'item-{index:04d}'),
                             destination=str(old_destination/f'item-{index:04d}'))), 'cancelled')
            for index in range(ITEMS)
        )
        db.executemany('INSERT INTO items(id,batch,position,request,state) VALUES(?,?,?,?,?)', rows)
    return batch_id, database


def exercise(desk, batch_id, database, record):
    run = desk.run
    desk.open_app('Files', FILES)
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: STATE(run).get('ui', {}).get('scale') == 1.5
             and not desk.window(FILES)['layout_pending'], 'the Files window fits a compact RFB output')
    ready = wait(lambda: REOPEN['reporting'](run), 'the actual Files window has loaded')
    desk.click(desk.window(FILES), ready['ui']['queueButton'])
    details = wait(lambda: REOPEN['queue_button'](run, 'details-batch-'+batch_id),
                   'the actual full batch Details button is available')
    desk.click(desk.window(FILES), details)
    start = wait(lambda: (value := STATE(run)) and not value['task_busy']
                 and (value['ui']['batchDetailsVisible'] or value['task_message']) and value,
                 'the worker finishes the first Details request')
    assert start['ui']['batchDetailsVisible'], start['task_message']

    def page(number):
        def current():
            value = STATE(run)
            ui = value['ui']
            navigation = ui.get('batchDetailsNavigation', {})
            return navigation if not value['task_busy'] and navigation.get('page') == number and ui['batchDetailsCount'] == PAGE else None
        return wait(current, 'the actual page and row count are visible')

    def positions(value, start_index):
        assert value['firstPosition'] == start_index and value['lastPosition'] == start_index+PAGE-1
        assert value['pages'] == ITEMS//PAGE

    initial = page(0)
    positions(initial, 0)
    assert not initial['previous']['enabled'] and initial['next']['enabled']
    record('the real Files dialog opens 4096 long-path items using only its first 64 rows')

    desk.click(desk.window(FILES), initial['last'])
    final = page(ITEMS//PAGE-1)
    positions(final, ITEMS-PAGE)
    assert not final['next']['enabled'] and not final['last']['enabled']
    record('Last reaches the final original item with stable position and no trailing page')

    desk.click(desk.window(FILES), final['previous'])
    previous = page(ITEMS//PAGE-2)
    positions(previous, ITEMS-2*PAGE)
    desk.click(desk.window(FILES), previous['next'])
    positions(page(ITEMS//PAGE-1), ITEMS-PAGE)
    record('Previous and Next preserve ordering in both directions at the end of the batch')

    desk.send('key', 'Escape')
    wait(lambda: not STATE(run)['ui']['batchDetailsVisible'], 'closing Details dismisses its model')
    assert STATE(run)['ui']['queueVisible']
    desk.click(desk.window(FILES), wait(lambda: REOPEN['queue_button'](run, 'details-batch-'+batch_id),
                                     'the same Details action is still available'))
    positions(page(0), 0)
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT COUNT(*) FROM items WHERE batch=? AND state="cancelled"', (batch_id,)).fetchone()[0] == ITEMS
    record('reopening Details begins at page one and the durable 4096 rows are preserved')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'files-queue-pages-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(mode=0o700, parents=True)
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    original_refs = [path_identity(path) for path in refs]
    sources = ('files/file_queue.py', 'files/task_worker.py', 'files/tasks.py', 'files/Files.qml',
               'scripts/verify-files-queue-pages.py', 'scripts/verify-files-queue-reopen.py')
    result = dict(passed=False, remote_input=args.remote_input, checks=[], item_count=ITEMS,
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        profile = SessionProfile(base/'profile')
        try:
            batch_id, database = fixture(profile, home)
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
        run = base/'session'
        with HELPERS.launch(run, home, profile.path, demo=False, remote=args.remote_input,
                            extra_args=('--profile', 'release')) as (_, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), batch_id, database, record)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in refs] == original_refs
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
