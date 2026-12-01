#!/usr/bin/env python3
"""Resolve repeated same-name conflicts through the real Files dialog."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import time
import traceback

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
REOPEN = runpy.run_path(str(ROOT/'scripts/verify-files-queue-reopen.py'))
HELPERS, FILES, STATE = REOPEN['HELPERS'], REOPEN['FILES'], REOPEN['state']
APPLICATION = REOPEN['APPLICATION']


def exercise(desk, home, profile, record):
    desk.open_app('Files', FILES)
    run = desk.run
    APPLICATION['expect_tabs'](run, [home], 0)
    database = profile/'state/luma/file-queue/queue.sqlite3'
    observed = {}

    def button(name):
        desk.click(desk.window(FILES), STATE(run)['ui'][name])

    def start(label, names, *, directory_target=None, fresh=None, reserved=None, move=False):
        source, destination = home/f'{label}-source', home/f'{label}-destination'
        source.mkdir()
        destination.mkdir()
        for name in names:
            (source/name).write_text(f'new {name}')
            if name == directory_target:
                (destination/name).mkdir()
                (destination/name/'original').write_text('directory original')
            elif name != fresh:
                (destination/name).write_text(f'old {name}')
        if reserved:
            (destination/reserved).write_text('reserved duplicate name')
        known = {batch['id'] for batch in STATE(run)['batches']}
        APPLICATION['navigate'](desk, source)
        APPLICATION['expect_tabs'](run, [source], 0)
        wait(lambda: STATE(run)['ui']['listingFocused'] and not STATE(run)['busy'],
             'the original listing receives focus')
        desk.send('key', 'ctrl+a')
        wait(lambda: len(STATE(run)['selected_rows']) == len(names), 'all fixture items are selected')
        desk.send('key', 'ctrl+x' if move else 'ctrl+c')
        description = '1 item' if len(names) == 1 else f'{len(names)} items'
        action = 'Cut' if move else 'Copied'
        wait(lambda: STATE(run)['task_message'] == f'{action} {description}.',
             'the original file list reaches the clipboard')
        APPLICATION['navigate'](desk, destination)
        APPLICATION['expect_tabs'](run, [destination], 0)
        wait(lambda: STATE(run)['ui']['listingFocused'] and STATE(run)['ui']['pasteFiles']['enabled'],
             'the destination accepts the file clipboard')
        desk.send('key', 'ctrl+v')
        batch = wait(lambda: next((item for item in STATE(run)['batches']
                                  if item['id'] not in known), None), 'the new real batch is admitted')
        observed[label] = batch['id']
        return source, destination

    def conflict(name, *, can_apply=True):
        def prompt():
            value = STATE(run)
            task, ui = value['task'], value['ui']
            return (task.get('state') == 'waiting_conflict' and ui.get('conflictItemId') == task['id']
                    and task.get('conflict', {}).get('name') == name and ui)
        ui = wait(prompt, f'the actual conflict for {name} is presented')
        assert bool(ui['conflictApplyRemaining']) is can_apply
        assert not ui['conflictApplyRemainingChecked']

    def apply(choice):
        button('conflictApplyRemaining')
        wait(lambda: STATE(run)['ui']['conflictApplyRemainingChecked'],
             'the actual apply-to-remaining checkbox is checked')
        button(choice)

    def settle(label, **expected):
        batch_id = observed[label]
        wait(lambda: not STATE(run)['task_busy'] and any(
            b['id'] == batch_id and b['counts'] == expected for b in STATE(run)['batches']),
            f'{label} reports {expected}')
        with sqlite3.connect(database) as db:
            counts = dict(db.execute('SELECT state, COUNT(*) FROM items WHERE batch=? GROUP BY state',
                                     (batch_id,)))
        assert counts == expected

    files = ('01.txt', '02.txt', '04.txt')
    source, dest = start('skip', (*files, '03-directory', '05-new.txt'),
                         directory_target='03-directory', fresh='05-new.txt')
    conflict('01.txt')
    apply('skipTask')
    conflict('03-directory')
    button('skipTask')
    settle('skip', skipped=4, completed=1)
    assert all((dest/name).read_text() == f'old {name}' for name in files)
    assert (dest/'03-directory/original').read_text() == 'directory original'
    assert (dest/'05-new.txt').read_bytes() == (source/'05-new.txt').read_bytes()
    record('Skip continues across regular files while a different kind prompts separately')

    source, dest = start('keep', files, reserved='02 (2).txt')
    conflict(files[0])
    apply('keepBoth')
    settle('keep', completed=3)
    for name, alternate in zip(files, ('01 (2).txt', '02 (3).txt', '04 (2).txt')):
        assert (dest/name).read_text() == f'old {name}'
        assert (dest/alternate).read_bytes() == (source/name).read_bytes()
    assert (dest/'02 (2).txt').read_text() == 'reserved duplicate name'
    record('Keep both gives every conflicting copy a free name and preserves all existing files')

    source, dest = start('replace', files, move=True)
    originals = {name: (dest/name).stat().st_ino for name in files}
    incoming = {name: (source/name).stat().st_ino for name in files}
    conflict(files[0])
    apply('replaceTask')
    settle('replace', completed=3)
    assert all((dest/name).read_text() == f'new {name}' and (dest/name).stat().st_ino == incoming[name]
               and not (source/name).exists() for name in files)
    record('one explicit Replace choice publishes all three original moved files')
    button('queueButton')
    undo = wait(lambda: REOPEN['queue_button'](run, 'undo-batch-'+observed['replace']),
                'Queue offers Undo completed for the original replacement batch')
    desk.click(desk.window(FILES), undo)
    settle('replace', undone=3)
    assert all((dest/name).read_text() == f'old {name}' and (dest/name).stat().st_ino == originals[name]
               for name in files)
    assert all((source/name).read_text() == f'new {name}' and (source/name).stat().st_ino == incoming[name]
               for name in files)
    desk.send('key', 'Escape')
    wait(lambda: not STATE(run)['ui']['queueVisible'], 'Queue closes')
    record('Undo completed restores all original contents and inodes after a repeated Replace')

    _, dest = start('single', ('one.txt',))
    conflict('one.txt', can_apply=False)
    button('cancelConflict')
    settle('single', cancelled=1)
    assert (dest/'one.txt').read_text() == 'old one.txt'
    with sqlite3.connect(database) as db:
        assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    record('a new single-item batch prompts again, hides the checkbox and can still be cancelled')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'files-batch-conflicts-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(mode=0o700, parents=True)
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    original_refs = [path_identity(path) for path in refs]
    sources = ('files/file_queue.py', 'files/task_worker.py', 'files/tasks.py', 'files/Files.qml',
               'scripts/verify-files-batch-conflicts.py')
    result = dict(remote_input=args.remote_input, passed=False, checks=[],
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with HELPERS.launch(run, home, profile, demo=False, remote=args.remote_input,
                            extra_args=('--profile', 'release')) as (_, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    if remote:
                        remote.configure_output(640, 480, 1.5)
                        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'the narrow RFB output is active')
                        result['output'] = dict(width=640, height=480, scale=1.5)
                    exercise(desk, home, profile, record)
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
