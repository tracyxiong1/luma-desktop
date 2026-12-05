#!/usr/bin/env python3
"""Submit and run or cancel a maximum-size file batch in the real Files window."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
from threading import Event, Thread
import time
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
REOPEN = runpy.run_path(str(ROOT/'scripts/verify-files-queue-reopen.py'))
HELPERS, FILES, STATE = REOPEN['HELPERS'], REOPEN['FILES'], REOPEN['state']
APPLICATION = REOPEN['APPLICATION']
TOTAL = 4096
CONFLICT_INDEX = 64
SNAPSHOT_PROCESS_GROUPS = runpy.run_path(str(ROOT/'scripts/measure-idle-resources.py'))['snapshot_process_groups']


def name(position):
    return f'file-{position:04}.txt'


def body(position):
    return f'original bytes {position:04}\n'.encode()


def files_usage(pid):
    groups, _ = SNAPSHOT_PROCESS_GROUPS({'files': pid})
    processes = groups['files']
    values = [process['pss_kib'] for process in processes.values()]
    if pid not in processes or any(value is None for value in values):
        return None
    return dict(pss_kib=sum(values), processes=len(processes))


@contextmanager
def sample_batch(pid, report):
    interval = 0.1
    stop = Event()
    samples = []

    def collect():
        while not stop.is_set():
            if usage := files_usage(pid):
                samples.append(usage)
            stop.wait(interval)

    baseline = files_usage(pid)
    sampler = Thread(target=collect)
    sampler.start()
    try:
        yield
    finally:
        stop.set()
        sampler.join()
        report['files_tree_pss'] = dict(interval_seconds=interval, samples=len(samples),
                                       before_paste=baseline,
                                       peak_observed=max(samples, key=lambda row: row['pss_kib'], default=None),
                                       after_batch=files_usage(pid))


def exercise(desk, profile, home, cancel, record, report, verify_files):
    source, destination = home/'source', home/'destination'
    original = desk.open_app('Files', FILES)
    verify_files(original['pid'])
    run = desk.run
    APPLICATION['expect_tabs'](run, [home], 0)
    APPLICATION['navigate'](desk, source)
    APPLICATION['expect_tabs'](run, [source], 0)
    wait(lambda: STATE(run)['ui']['listingFocused'], 'the actual source listing receives focus')
    desk.send('key', 'ctrl+a')
    wait(lambda: len(STATE(run)['selected_rows']) == TOTAL, 'the real selection contains 4096 items')
    desk.send('key', 'ctrl+c')
    wait(lambda: STATE(run)['task_message'] == f'Copied {TOTAL} items.', 'the original file list reaches the clipboard')
    record('Ctrl+A and Copy select all 4096 real source files')
    APPLICATION['navigate'](desk, destination)
    APPLICATION['expect_tabs'](run, [destination], 0)
    wait(lambda: STATE(run)['ui']['listingFocused'] and STATE(run)['ui']['pasteFiles']['enabled'],
         'the destination window accepts the original file clipboard')
    def find_batch():
        return next((batch for batch in STATE(run)['batches'] if batch['total'] == TOTAL), None)

    def conflict_visible():
        value = STATE(run)
        return (value['ui']['conflictVisible'] and
                value['task'].get('conflict', {}).get('name') == name(CONFLICT_INDEX) and value)

    with sample_batch(original['pid'], report):
        before = time.monotonic()
        desk.send('key', 'ctrl+v')
        batch = wait(find_batch, 'the full 4096-item batch is admitted', 15)
        report['admitted_seconds'] = round(time.monotonic() - before, 3)
        assert batch['operation'] == 'copy' and batch['finished'] < TOTAL
        record('the 4096 original paths enter one durable batch via the real Paste action')

        if cancel:
            conflict = wait(conflict_visible, 'the original batch waits at the conflicting destination', 60)
            snapshot = find_batch()
            assert snapshot['finished'] == CONFLICT_INDEX
            assert snapshot['counts'] == {'completed': CONFLICT_INDEX, 'running': 1,
                                          'queued': TOTAL - CONFLICT_INDEX - 1}
            record('the real conflict opens with exact completed, running and unstarted counts')
            desk.click(desk.window(FILES), conflict['ui']['cancelConflict'])
            expected = {'completed': CONFLICT_INDEX, 'cancelled': TOTAL - CONFLICT_INDEX}
        else:
            wait(lambda: (value := find_batch()) and 0 < value['finished'] < TOTAL,
                 'the first committed items appear in the active batch', 20)
            APPLICATION['navigate'](desk, home)
            APPLICATION['expect_tabs'](run, [home], 0)
            assert STATE(run)['task_busy']
            record('address navigation continues while the large batch is copying')
            expected = {'completed': TOTAL}

        final = wait(lambda: not STATE(run)['task_busy'] and (value := find_batch())
                     and value['counts'] == expected and value,
                     'the durable batch reports the expected terminal counters', 260)
        report['elapsed_seconds'] = round(time.monotonic() - before, 3)
    report['final_counts'] = final['counts']
    copied = CONFLICT_INDEX if cancel else TOTAL
    assert len(list(destination.iterdir())) == copied + int(cancel)
    assert all((source/name(i)).read_bytes() == body(i) for i in range(TOTAL))
    assert all((destination/name(i)).read_bytes() == body(i) for i in range(copied))
    if cancel:
        assert (destination/name(CONFLICT_INDEX)).read_bytes() == b'existing destination'
        assert not any((destination/name(i)).exists() for i in range(CONFLICT_INDEX+1, TOTAL))
        record('cancelling the 4096-item batch preserves the first 64 outputs and the existing destination')
    else:
        record('all 4096 copies preserve exact destination bytes and original source files')
    database = profile/'state/luma/file-queue/queue.sqlite3'
    with sqlite3.connect(database) as db:
        counts = dict(db.execute('SELECT state,COUNT(*) FROM items WHERE batch=? GROUP BY state', (batch['id'],)))
        assert counts == expected and db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    record('the original SQLite batch contains all 4096 terminal rows and passes integrity_check')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--cancel-at-conflict', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'files-queue-capacity-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    (home/'source').mkdir(mode=0o700, parents=True)
    (home/'destination').mkdir()
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    original_refs = [path_identity(path) for path in refs]
    sources = ('files/file_queue.py', 'files/task_worker.py', 'files/tasks.py', 'files/Files.qml',
               'files/file_clipboard.py')
    verifier = Path(__file__)
    helper = ROOT/'scripts/measure-idle-resources.py'
    result = dict(passed=False, remote_input=args.remote_input, cancellation=args.cancel_at_conflict, checks=[],
                  verifier_sha256=hashlib.sha256(verifier.read_bytes()).hexdigest(),
                  usage_helper_sha256=hashlib.sha256(helper.read_bytes()).hexdigest())

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, HELPERS.launch
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            product, bundle, launch = HELPERS.installed_launch(store, bundle_name)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
        result['source_sha256'] = {name: hashlib.sha256((product/name).read_bytes()).hexdigest()
                                   for name in sources}

        def verify_files(pid):
            if bundle:
                proof['verify_qt'](pid, product, 'files/main.py')

        for i in range(TOTAL):
            (home/'source'/name(i)).write_bytes(body(i))
        if args.cancel_at_conflict:
            (home/'destination'/name(CONFLICT_INDEX)).write_bytes(b'existing destination')
        extra_args = () if bundle else ('--profile', 'release')
        with launch(run, home, profile, demo=False, remote=args.remote_input,
                    extra_args=extra_args) as (_, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                proof['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), profile, home,
                             args.cancel_at_conflict, record, result, verify_files)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in refs] == original_refs
        record('the private session stops and the reference display is unchanged')
        if bundle:
            assert Releases(Path(store)).validate(bundle_name) == (product, bundle)
            record('the desktop and Files use the selected installed bundle and its seal remains valid')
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
