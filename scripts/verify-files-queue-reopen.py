#!/usr/bin/env python3
"""Recover older outstanding batches through Files after a new login."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid

from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS = APPLICATION['helpers']
FILES, FILES_ID = APPLICATION['FILES'], APPLICATION['FILES_ID']


@contextmanager
def request(environment, operation, **fields):
    command = [sys.executable, str(ROOT/'files/task_worker.py')]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env=environment, bufsize=0) as worker:
        worker.stdin.write((json.dumps(dict(operation=operation, id=str(uuid.uuid4()),
                                           parent_pid=os.getpid(), **fields))+'\n').encode())
        worker.stdin.flush()
        try:
            yield worker
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=5)


def item(source, destination):
    file = source.lstat()
    identity = dict(dev=file.st_dev, ino=file.st_ino, mode=file.st_mode, size=file.st_size,
                    mtime=file.st_mtime_ns, ctime=file.st_ctime_ns)
    return dict(source=str(source), destination=str(destination), source_identity=identity)


def enqueue(environment, *items):
    with request(environment, 'enqueue_batch', file_operation='copy', items=items) as worker:
        events = [json.loads(line) for line in worker.stdout]
        assert worker.wait(timeout=5) == 0
    return next(event['batch']['id'] for event in events if event['event'] == 'batch_accepted')


def interrupt_at_conflict(environment, batch_id):
    with request(environment, 'run_batch', target_id=batch_id) as worker:
        for _ in range(12):
            assert select.select([worker.stdout], [], [], 5)[0], 'the worker did not report the conflict'
            event = json.loads(worker.stdout.readline())
            if event.get('task', {}).get('state') == 'waiting_conflict':
                task = event['task']
                worker.kill()
                assert worker.wait(timeout=5) == -signal.SIGKILL
                return task
    raise AssertionError('the original item never reached its conflict')


def add_settled_history(database, count):
    # Represent the older user's accumulated terminal metadata without copying
    # fixture bytes 108 times. The outstanding batches themselves are real.
    with sqlite3.connect(database) as db:
        after = db.execute('SELECT MAX(MAX(created,updated_ns)) FROM batches').fetchone()[0]
        for index in range(count):
            batch_id, child = str(uuid.uuid4()), str(uuid.uuid4())
            db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                       (batch_id, after + 1 + index, 'copy', 'cancelled'))
            db.execute('INSERT INTO items(id,batch,position,request,state) VALUES(?,?,?,?,?)',
                       (child, batch_id, 0, '{}', 'cancelled'))


def state(run):
    return APPLICATION['files_state'](run)


def reporting(run):
    value = state(run)
    return value if value.get('ui') and not value['task_busy'] and not value['busy'] else None


def queue_button(run, name):
    return next((item['geometry'] for item in state(run)['ui'].get('batchButtons', ())
                 if item['name'] == name), None)


def verify_queue_keyboard(desk, pid):
    def view():
        return state(desk.run)['ui']

    for _ in range(6):
        if view()['focusItem'] == 'file-task-queue':
            break
        desk.send('key', 'Tab')
        time.sleep(.12)
    assert view()['focusItem'] == 'file-task-queue', 'Tab does not reach the Queue list'

    def scroll():
        return view()['queueScroll']

    assert scroll()['atBeginning']
    desk.send('key', 'Down')
    first = wait(lambda: y if (y := scroll()['y']) > 0 else None,
                 'Down scrolls the task queue')
    desk.send('key', 'Page_Down')
    lower = wait(lambda: y if (y := scroll()['y']) > first else None,
                 'Page Down scrolls farther in the queue')
    desk.send('key', 'Page_Up')
    wait(lambda: scroll()['y'] < lower, 'Page Up returns toward the first batch')
    desk.send('key', 'Up')
    wait(lambda: scroll()['atBeginning'], 'Up returns to the beginning of the queue')
    desk.send('key', 'End')
    wait(lambda: scroll()['atEnd'], 'End reaches the last settled batch')
    assert view()['focusItem'] == 'file-task-queue'

    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessibility(desk.session, desk.run)
    try:
        wait(lambda: actor.request('retarget', pid=pid), 'the reopened Files registers with AT-SPI')
        node = actor.node('File task queue entries', 'list', focused=True)
        assert 'focusable' in node['states']
    finally:
        actor.close()

    desk.send('key', 'Home')
    wait(lambda: scroll()['atBeginning'], 'Home returns to the outstanding batches')
    return {key: node[key] for key in ('name', 'role', 'states')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--remote-exporter-build', type=Path)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.remote_exporter_build and not args.remote_input:
        parser.error('--remote-exporter-build requires --remote-input')
    if args.remote_exporter_build and args.installed_bundle:
        parser.error('the installed bundle supplies its own remote exporter')
    reopened_flags = ['--profile', 'release']
    if args.remote_exporter_build:
        reopened_flags += ['--remote-exporter-build', str(args.remote_exporter_build.resolve())]
    base = ROOT/'.local/verification'/f'files-queue-reopen-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700, parents=True)
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    original_refs = [path_identity(path) for path in refs]
    sources = ('files/file_queue.py', 'files/task_worker.py', 'files/tasks.py', 'files/Files.qml',
               'files/recovery.py', 'scripts/verify-files-queue-reopen.py', 'scripts/verify-session-profile.py',
               'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py')
    result = dict(remote_input=args.remote_input, passed=False, checks=[], builds=[],
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        launch = HELPERS.launch
        if args.installed_bundle:
            store, name = args.installed_bundle
            product, bundle, launch = HELPERS.installed_launch(store, name)
            releases = Releases(Path(store))
            release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            for source in ('files/file_queue.py', 'files/task_worker.py', 'files/tasks.py', 'files/Files.qml'):
                assert hashlib.sha256((product/source).read_bytes()).hexdigest() == result['source_sha256'][source], source
        lease = SessionProfile(profile)
        try:
            environment = dict(os.environ, HOME=str(home), **lease.environment())
        finally:
            lease.close()
        source = home/'original.txt'
        source.write_bytes(b'original source\x00')
        original_inode = source.stat().st_ino
        conflict = home/'occupied.txt'
        conflict.write_bytes(b'old destination')
        sibling = home/'sibling.txt'
        sibling.write_bytes(b'previously unstarted sibling')
        queued, second = home/'resumed.txt', home/'unstarted.txt'
        idle_id = enqueue(environment, item(source, queued))
        interrupted_id = enqueue(environment, item(source, conflict), item(sibling, second))
        interrupted = interrupt_at_conflict(environment, interrupted_id)
        old_copy = home/'older-copy.txt'
        old_id = enqueue(environment, item(source, old_copy))
        with request(environment, 'run_batch', target_id=old_id) as worker:
            events = [json.loads(line) for line in worker.stdout]
            assert worker.wait(timeout=5) == 0 and not any(event.get('event') == 'error' for event in events)
        assert old_copy.read_bytes() == source.read_bytes()
        assert not queued.exists() and not second.exists()
        db_path = profile/'state/luma/file-queue/queue.sqlite3'
        result['fixture'] = dict(queued=idle_id, interrupted=interrupted_id, interrupted_item=interrupted['id'],
                                 older_completed=old_id)

        run = base/'original'
        with launch(run, home, profile, demo=False, extra_args=('--profile', 'release')) as (_, session):
            result['builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = HELPERS.Desktop(run, session, control)
                window = desk.open_app('Files', FILES)
                pid = window['pid']
                wait(lambda: APPLICATION['saved'](profile/'state/applications.json', {FILES_ID}),
                     'Files is saved in the selected session profile')
                original = wait(lambda: (value := reporting(run)) and
                                {idle_id, interrupted_id} <= {row['id'] for row in value['batches']},
                                'both real jobs are accessible before leaving the first session')
                assert original and not queued.exists() and not second.exists()
        record('the original desktop shuts down with one queued and one interrupted batch')

        add_settled_history(db_path, 100)
        run = base/'reopened'
        with launch(run, home, profile, demo=False, restore_apps=True, remote=args.remote_input,
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}, extra_args=reopened_flags) as (_, session):
            result['builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    reopened = wait(lambda: desk.window(FILES), 'the new session automatically restores Files')
                    assert reopened['pid'] != pid
                    if args.installed_bundle:
                        release_checks['verify_compositor'](session, product, bundle)
                        release_checks['verify_qt'](reopened['pid'], product, 'files/main.py')
                    activate_window_menu(control, run, reopened['id'], desk.send)
                    value = wait(lambda: reporting(run), 'the automatically restored Files has loaded')
                    desk.click(desk.window(FILES), value['ui']['queueButton'])
                    wait(lambda: state(run)['ui']['queueVisible'] and not state(run)['task_busy'],
                         'the real Queue is opened after login')
                    view = state(run)
                    result['reopened_batch_ids'] = [batch['id'] for batch in view['batches']]
                    assert {row['id'] for row in view['batches'][:2]} == {idle_id, interrupted_id}, view['batches'][:3]
                    assert len(view['batches']) == 102
                    assert not queued.exists() and not second.exists()
                    assert conflict.read_bytes() == b'old destination'
                    record('on a new Files process both older unfinished batches are shown before 100 settled batches')

                    record('the task queue scrolls by keyboard and exposes the focused list to AT-SPI',
                           accessible_list=verify_queue_keyboard(desk, reopened['pid']))

                    def resume(batch_id):
                        button = wait(lambda: queue_button(run, 'resume-batch-'+batch_id),
                                      'the earlier unfinished batch has the real Resume button')
                        desk.click(desk.window(FILES), button)

                    def outcome(batch_id, expected_counts):
                        return wait(lambda: not state(run)['task_busy'] and next(
                            (row for row in state(run)['batches'] if row['id'] == batch_id
                             and row['counts'] == expected_counts), None),
                            'the recorded batch reaches the expected durable result')

                    def queue_page(page):
                        def current():
                            ui = state(run)['ui']
                            nav = ui.get('queueNavigation', {})
                            if nav.get('page') == page and not nav['loading'] and nav['pages'] == 2:
                                return nav
                        return wait(current, f'the Queue shows page {page + 1} of two')

                    latest = queue_page(0)
                    assert old_id not in latest['ids'] and len(latest['ids']) == 102
                    desk.click(desk.window(FILES), latest['older'])
                    earlier = queue_page(1)
                    assert set(earlier['ids'][:2]) == {idle_id, interrupted_id} and earlier['ids'][2:] == [old_id]
                    details = wait(lambda: queue_button(run, 'details-batch-'+old_id),
                                   'the earlier settled batch has a Details button')
                    desk.click(desk.window(FILES), details)
                    wait(lambda: state(run)['ui']['batchDetailsVisible'] and not state(run)['task_busy'],
                         'the earlier completed copy opens in real Details')
                    desk.send('key', 'Escape')
                    wait(lambda: not state(run)['ui']['batchDetailsVisible'], 'closing Details returns to the Queue')
                    assert queue_page(1)['ids'][2:] == [old_id]
                    record('the Older page keeps unfinished batches visible and opens Details for the older copy')

                    undo = wait(lambda: queue_button(run, 'undo-batch-'+old_id),
                                'the earlier completed batch has an Undo completed button')
                    desk.click(desk.window(FILES), undo)
                    outcome(old_id, {'undone': 1})
                    assert not old_copy.exists() and source.stat().st_ino == original_inode
                    desk.click(desk.window(FILES), queue_page(1)['newer'])
                    assert old_id in queue_page(0)['ids']
                    record('undoing the older batch removes its copy and brings its updated result to the latest page')

                    resume(idle_id)
                    assert outcome(idle_id, {'completed': 1})['remaining'] == 0
                    assert queued.read_bytes() == source.read_bytes()
                    record('the older queued item runs only after the user activates Resume unstarted')

                    resume(interrupted_id)
                    outcome(interrupted_id, {'completed': 1, 'needs_attention': 1})
                    assert second.read_bytes() == sibling.read_bytes()
                    assert source.stat().st_ino == original_inode and conflict.read_bytes() == b'old destination'
                    receipt = profile/'state/luma/file-tasks'/(interrupted['id']+'.json')
                    assert json.loads(receipt.read_bytes())['state'] == 'waiting_conflict'
                    record('Resume runs only the unstarted sibling and preserves the original interrupted receipt')

                    details = wait(lambda: queue_button(run, 'details-batch-'+interrupted_id),
                                   'the interrupted batch has the real Details button')
                    desk.click(desk.window(FILES), details)
                    wait(lambda: state(run)['ui']['batchDetailsVisible'] and not state(run)['task_busy'],
                         'the original interrupted batch opens in Details')
                    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                    actor = accessibility(session, run)
                    try:
                        wait(lambda: actor.request('retarget', pid=reopened['pid']), 'the reopened Files has registered with AT-SPI')
                        button = actor.node('Review recovery…', 'push button')
                        assert actor.request('press', path=button['path'])
                    finally:
                        actor.close()
                    view = wait(lambda: (value := state(run)['ui'])['recoveryVisible']
                                and value['recoveryPlan']['can_apply'] and value,
                                'the recovered session shows the real confirmation')
                    assert view['recoveryPlan']['target_id'] == interrupted['id']
                    desk.click(desk.window(FILES), view['recoveryAccept'])
                    outcome(interrupted_id, {'completed': 1, 'recovered': 1})
                    assert json.loads(receipt.read_bytes())['state'] == 'recovered'
                    assert source.stat().st_ino == original_inode and conflict.read_bytes() == b'old destination'
                    assert second.read_bytes() == sibling.read_bytes()
                    record('the old interrupted item can be reviewed from Queue Details and confirmed after login')

                    with sqlite3.connect(db_path) as db:
                        assert db.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 103
                        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
                    record('the recent view limit preserves original SQLite records')
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in refs] == original_refs
        if args.installed_bundle:
            assert releases.validate(name) == (product, bundle)
        record('both private sessions retire and leave the reference display intact')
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
