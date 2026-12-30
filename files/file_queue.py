"""Durable batch admission; all file mutations still use v2 Task receipts."""
from contextlib import contextmanager
import fcntl
from functools import cache
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from unicodedata import normalize
import uuid

import task_worker as w
from file_names import copy_path
from scan import display

RECENT_SETTLED_LIMIT = 100
DETAILS_PAGE_SIZE = 64
DETAILS_QUERY_LIMIT = 256
REVIEW_STATES = ('failed', 'needs_attention')
BATCH_PROGRESS_INTERVAL = .1
SAMPLED_BATCH_MIN_ITEMS = 64
UNSETTLED_STATES = ('queued', 'running', 'needs_attention')
UNSETTLED_SQL = 'state IN ("queued","running","needs_attention")'
PENDING_BATCHES_SQL = f'''WITH pending AS (
    SELECT batch AS id FROM items WHERE {UNSETTLED_SQL}
    UNION SELECT id FROM batches WHERE cancel_requested=1
)'''


@contextmanager
def transaction(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback();raise


def connect(directory):
    folder=w.secure_dir(directory.parent/'file-queue');path=folder/'queue.sqlite3'
    try:
        fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    except FileExistsError:pass
    info=os.lstat(path)
    if not stat.S_ISREG(info.st_mode)or info.st_uid!=os.getuid()or info.st_mode&0o077:
        raise ValueError('The queue database must be a private file owned by you')
    db=sqlite3.connect(path,timeout=5,isolation_level=None)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON');db.execute('PRAGMA synchronous=FULL')
    with transaction(db):
        db.execute('CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, created INTEGER NOT NULL, '
                   'operation TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL DEFAULT "", '
                   'cancel_requested INTEGER NOT NULL DEFAULT 0, updated_ns INTEGER NOT NULL DEFAULT 0)')
        columns = {column['name'] for column in db.execute('PRAGMA table_info(batches)')}
        if 'cancel_requested' not in columns:
            db.execute('ALTER TABLE batches ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0')
        if 'updated_ns' not in columns:
            db.execute('ALTER TABLE batches ADD COLUMN updated_ns INTEGER NOT NULL DEFAULT 0')
        db.execute('CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, batch TEXT NOT NULL REFERENCES batches(id), position INTEGER NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(batch,position))')
        db.execute('CREATE INDEX IF NOT EXISTS items_batch ON items(batch,position)')
        db.execute(f'CREATE INDEX IF NOT EXISTS items_unsettled ON items(batch) WHERE {UNSETTLED_SQL}')
        db.execute('CREATE INDEX IF NOT EXISTS batches_cancelling ON batches(id) WHERE cancel_requested=1')
        db.execute('CREATE INDEX IF NOT EXISTS batches_recent ON batches(MAX(created,updated_ns) DESC,id DESC)')
        db.execute('CREATE TABLE IF NOT EXISTS retries(item TEXT PRIMARY KEY REFERENCES items(id), batch TEXT NOT NULL UNIQUE REFERENCES batches(id))')
        db.execute('CREATE TABLE IF NOT EXISTS trash_plans(id TEXT PRIMARY KEY, pid INTEGER NOT NULL, birth TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS trash_plan_items(plan TEXT NOT NULL REFERENCES trash_plans(id) '
                   'ON DELETE CASCADE, id TEXT NOT NULL, position INTEGER NOT NULL, request TEXT NOT NULL, '
                   'PRIMARY KEY(plan, position))')
        db.execute('CREATE TABLE IF NOT EXISTS dispatch(position INTEGER PRIMARY KEY AUTOINCREMENT, '
                   'batch TEXT NOT NULL UNIQUE REFERENCES batches(id), pid INTEGER NOT NULL, birth TEXT NOT NULL)')
    return db


def valid_id(value):
    if str(uuid.UUID(value))!=value:raise ValueError('Invalid batch ID')
    return value


@cache
def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def process_birth(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    if fields[0] in ('Z', 'X'):
        return None
    return f'{boot_id()}:{fields[19]}'


def reserve_dispatch(db, batch_id, pid):
    birth = process_birth(pid)
    if birth is None:
        raise w.Cancelled()
    db.execute('INSERT INTO dispatch(batch,pid,birth) VALUES(?,?,?)', (batch_id, pid, birth))


def prune_dispatch(db):
    # Retire only execution reservations. Interrupted or queued receipts remain visible.
    db.execute('DELETE FROM dispatch WHERE EXISTS '
               '(SELECT 1 FROM batches WHERE batches.id=dispatch.batch AND batches.state != "queued")')
    parents = {}
    for row in db.execute('SELECT DISTINCT pid,birth FROM dispatch').fetchall():
        pid = row['pid']
        if pid not in parents:
            parents[pid] = process_birth(pid)
        if row['birth'] != parents[pid]:
            db.execute('DELETE FROM dispatch WHERE pid=? AND birth=?', (pid, row['birth']))


def wait_for_dispatch(request, channel, directory, lock):
    batch_id = valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            prune_dispatch(db)
            summary_row = summary(db, batch_id)
            if summary_row['state'] == 'queued':
                reservation = db.execute('SELECT pid FROM dispatch WHERE batch=?', (batch_id,)).fetchone()
                if reservation is None:
                    reserve_dispatch(db, batch_id, os.getpid())
                elif reservation['pid'] != request['parent_pid']:
                    raise ValueError('This batch is already scheduled by another Files process.')
        try:
            while True:
                channel.poll()
                if db.execute('SELECT state FROM batches WHERE id=?', (batch_id,)).fetchone()[0] == 'cancelled':
                    # Another window's cancellation reply went to its own worker.
                    # The waiting runner must also report this batch's final state.
                    channel.emit(event='batch', batch=summary(db, batch_id))
                    return False
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(.05)
                    continue
                with transaction(db):
                    prune_dispatch(db)
                    state = db.execute('SELECT state FROM batches WHERE id=?', (batch_id,)).fetchone()[0]
                    head = db.execute('SELECT batch FROM dispatch ORDER BY position LIMIT 1').fetchone()
                if state != 'queued' or (head is not None and head['batch'] == batch_id):
                    return True
                fcntl.flock(lock, fcntl.LOCK_UN)
                time.sleep(.05)
        except w.Cancelled:
            cancel(request, channel, directory)
            return False


def abandon_dispatch(request, directory):
    with connect(directory) as db:
        with transaction(db):
            db.execute('DELETE FROM dispatch WHERE batch=? AND pid=? AND birth=?',
                       (valid_id(request['target_id']), request['parent_pid'], process_birth(request['parent_pid'])))


def summary(db,batch_id):
    row=db.execute('SELECT batches.*, dispatch.position AS dispatch_order FROM batches '
                   'LEFT JOIN dispatch ON dispatch.batch=batches.id WHERE batches.id=?',(batch_id,)).fetchone()
    if row is None:raise ValueError('This batch does not exist')
    value=dict(row)
    value['cancel_requested'] = bool(value['cancel_requested'])
    counts=dict(db.execute('SELECT state,count(*) FROM items WHERE batch=? GROUP BY state',(batch_id,)))
    value.update(total=sum(counts.values()),counts=counts,remaining=counts.get('queued',0),
                 finished=sum(n for state,n in counts.items()if state not in ('queued','running')))
    value['can_undo_completed'] = bool(value['operation'] not in ('purge_trash', 'purge_selected_trash', 'empty_trash')
                                       and counts.get('completed') and not value['remaining']
                                       and not counts.get('running') and not counts.get('needs_attention'))
    retry = db.execute('SELECT item FROM retries WHERE batch=?', (batch_id,)).fetchone()
    if retry is not None:
        value['retry_of'] = retry['item']
    return value


def settled_state(batch):
    counts = batch['counts']
    if counts.get('running') or counts.get('needs_attention') or batch['remaining']:
        return 'needs_attention'
    if counts.get('completed') == batch['total']:
        return 'completed'
    if counts.get('undone') == batch['total']:
        return 'undone'
    return 'partial'


def finished_run_state(batch):
    counts = batch['counts']
    if counts.get('cancelled'):
        return 'cancelled'
    if counts.get('completed') == batch['total']:
        return 'completed'
    if counts.get('skipped') == batch['total']:
        return 'skipped'
    return 'partial' if counts.get('completed') else 'failed'


def finish_cancellation(db, batch_id):
    db.execute('UPDATE items SET state="cancelled" WHERE batch=? AND state="queued"', (batch_id,))
    db.execute('UPDATE items SET state="needs_attention" WHERE batch=? AND state="running"', (batch_id,))
    batch = summary(db, batch_id)
    state = 'needs_attention' if batch['counts'].get('needs_attention') else finished_run_state(batch)
    db.execute('UPDATE batches SET state=?,cancel_requested=0,updated_ns=? WHERE id=?',
               (state, time.time_ns(), batch_id))
    db.execute('DELETE FROM dispatch WHERE batch=?', (batch_id,))


def reconcile_item(db, directory, item):
    receipt = item_receipt(directory, item['id'])
    state = receipt.get('state')
    if (state in ('preparing', 'running', 'waiting_conflict', 'committing', 'undoing', 'recovering')
            or (state is None and item['state'] == 'running')):
        state = 'needs_attention'
    if (state in ('completed', 'failed', 'cancelled', 'skipped', 'undone', 'recovered', 'needs_attention')
            and state != item['state']):
        db.execute('UPDATE items SET state=? WHERE id=?', (state, item['id']))


def batch_pending(row):
    return row['cancel_requested'] or any(row['counts'].get(state) for state in UNSETTLED_STATES)


def history(directory, idle=False):
    return history_view(directory, idle)['batches']


def history_view(directory, idle=False, page=None):
    paged = page is not None
    if paged and (type(page) is not int or page < 0):
        raise ValueError('Invalid batch history page.')
    with connect(directory) as db:
        if idle:
            with transaction(db):
                prune_dispatch(db)
        # A long finished history must never evict work the user can still resume or review.
        db.execute('BEGIN')
        try:
            pages = 1
            if paged:
                settled = db.execute(PENDING_BATCHES_SQL +
                    ' SELECT count(*) FROM batches WHERE id NOT IN (SELECT id FROM pending)').fetchone()[0]
                pages = max(1, (settled + RECENT_SETTLED_LIMIT - 1) // RECENT_SETTLED_LIMIT)
                page = min(page, pages - 1)
            visible = db.execute(PENDING_BATCHES_SQL + ''',
                recent AS (
                    SELECT id FROM batches WHERE id NOT IN (SELECT id FROM pending)
                    ORDER BY MAX(created,updated_ns) DESC,id DESC LIMIT ? OFFSET ?
                )
                SELECT id FROM pending UNION ALL SELECT id FROM recent
            ''', (RECENT_SETTLED_LIMIT, (page or 0) * RECENT_SETTLED_LIMIT)).fetchall()
            rows = [summary(db, row['id']) for row in visible]
        finally:
            db.rollback()
        if idle:
            for row in rows:
                with transaction(db):
                    for item in db.execute('SELECT id,state FROM items WHERE batch=? AND state IN ("running","needs_attention","completed","undone")',(row['id'],)).fetchall():
                        reconcile_item(db, directory, item)
                    row.update(summary(db,row['id']))
                    if row['cancel_requested']:
                        # The runner retired before handling the durable cancellation.
                        finish_cancellation(db, row['id'])
                        row.update(summary(db, row['id']))
                    # Receipts may have settled every item before the final DB write.
                    elif row['state']=='running' and row['counts'].keys()<={'completed','failed','skipped','cancelled'}:
                        row['state']=finished_run_state(row)
                        db.execute('UPDATE batches SET state=? WHERE id=?',(row['state'],row['id']))
                if row['state'] in ('running','needs_attention','partial','completed','undone'):
                    row['state'] = settled_state(row)
                elif row['counts'].get('needs_attention'):
                    row['state'] = 'needs_attention'
        recent, pending = [], []
        for row in sorted(rows, key=lambda row: (max(row['created'], row['updated_ns']), row['id']), reverse=True):
            if batch_pending(row):
                pending.append(row)
            else:
                recent.append(row)
        return dict(page=page or 0, pages=pages, batches=pending + recent[:RECENT_SETTLED_LIMIT])


def prepare_empty_trash(request, channel, directory):
    from trash_entries import entries
    plan_id = valid_id(request['id'])
    owner = request['parent_pid']
    birth = process_birth(owner)
    if birth is None:
        raise w.Cancelled()
    planned = []
    for position, item in enumerate(entries(channel, bind_directories=True)):
        item_id = str(uuid.uuid4())
        child = dict(id=item_id, operation='purge_trash', source=item['path'], trash_entry=item)
        if 'trash_directories' not in item:
            child['preflight_error'] = 'The Trash location is unavailable or is no longer private.'
        planned.append((plan_id, item_id, position, json.dumps(child, ensure_ascii=True)))
    channel.poll()
    with connect(directory) as db:
        with transaction(db):
            for stale in db.execute('SELECT DISTINCT pid,birth FROM trash_plans').fetchall():
                if process_birth(stale['pid']) != stale['birth']:
                    db.execute('DELETE FROM trash_plans WHERE pid=? AND birth=?', (stale['pid'], stale['birth']))
            if planned:
                db.execute('INSERT INTO trash_plans VALUES(?,?,?)', (plan_id, owner, birth))
                db.executemany('INSERT INTO trash_plan_items VALUES(?,?,?,?)', planned)
    channel.emit(event='empty_trash_plan', plan_id=plan_id, count=len(planned))


def discard_empty_trash(request, directory):
    pid = request['parent_pid']
    with connect(directory) as db:
        db.execute('DELETE FROM trash_plans WHERE id=? AND pid=? AND birth=?',
                   (valid_id(request['target_id']), pid, process_birth(pid)))


def enqueue_empty_trash(request, channel, directory):
    plan = valid_id(request['trash_plan'])
    batch = valid_id(request['id'])
    owner = request['parent_pid']
    with connect(directory) as db:
        with transaction(db):
            if not db.execute('SELECT 1 FROM trash_plans WHERE id=? AND pid=? AND birth=?',
                              (plan, owner, process_birth(owner))).fetchone():
                raise ValueError('Review the Trash items again before emptying.')
            db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                       (batch, time.time_ns(), 'empty_trash', 'queued'))
            db.execute('INSERT INTO items SELECT id, ?, position, request, "queued" FROM trash_plan_items WHERE plan=?',
                       (batch, plan))
            db.execute('DELETE FROM trash_plans WHERE id=?', (plan,))
            if request.get('schedule'):
                reserve_dispatch(db, batch, owner)
        channel.emit(event='batch_accepted', batch=summary(db, batch))


def enqueue(request,channel,directory):
    if request['file_operation'] == 'empty_trash':
        return enqueue_empty_trash(request, channel, directory)
    batch_id=valid_id(request['id']);items=request['items'];operation=request['file_operation']
    if operation not in ('copy', 'move', 'rename', 'trash', 'mkdir', 'restore_trash', 'purge_trash', 'purge_selected_trash'):
        raise ValueError('Unknown batch operation')
    if not 1<=len(items)<=4096:raise ValueError('Select between 1 and 4096 items for one batch')
    batch_rename = request.get('batch_rename_folder')
    if operation == 'rename' and len(items) != 1 and batch_rename is None:
        raise ValueError('Rename one item at a time')
    if operation == 'mkdir' and len(items) != 1:raise ValueError('Create one folder at a time')
    if operation == 'purge_trash' and len(items) != 1:raise ValueError('Confirm one Trash item at a time')
    duplicate = request.get('duplicate_folder')
    clipboard = request.get('clipboard_destination')
    in_place = duplicate if batch_rename is None else batch_rename
    if in_place is not None:
        expected_operation = 'copy' if batch_rename is None else 'rename'
        if operation != expected_operation or clipboard is not None or (duplicate is not None and batch_rename is not None):
            raise ValueError('This operation requires the original folder')
        original_parent = Path(in_place['path']).resolve(strict=True)
        original_identity = in_place['identity']
        current = w.identity(original_parent)
        if not stat.S_ISDIR(current['mode']) or any(current[key] != original_identity[key] for key in ('dev', 'ino')):
            raise ValueError('The original folder changed. Reopen it and try again.')
        original_name_max = os.pathconf(original_parent, 'PC_NAME_MAX')
    if clipboard is not None:
        if operation not in ('copy', 'move'):
            raise ValueError('Clipboard files can only be copied or moved')
        folder_row = clipboard.get('folder_row', False)
        folder_identity = clipboard['identity']
        drop_link = None
        drop_tab = None
        location = clipboard.get('location_drop', False)
        if clipboard.get('tab_drop') or location:
            drop_tab = dict(path=clipboard['path'], identity=folder_identity)
            if location:
                drop_tab['location'] = True
            folder = w.resolve_drop_tab(drop_tab)
            if location and (link_identity := clipboard.get('link_identity')):
                drop_link = dict(path=w.absolute_item(clipboard['path']), identity=link_identity)
                w.resolve_drop_link(drop_link, folder)
        elif folder_row:
            folder = Path(w.absolute_item(clipboard['path']))
            if link_identity := clipboard.get('link_identity'):
                drop_link = dict(path=str(folder), identity=link_identity)
                if clipboard.get('paste'):
                    drop_link['paste'] = True
                folder = w.resolve_drop_link(drop_link)
        else:
            folder = Path(clipboard['path']).resolve(strict=True)
        current = w.identity(folder)
        if not stat.S_ISDIR(current['mode']) or any(current[key] != folder_identity[key] for key in ('dev', 'ino')):
            if (folder_row and not clipboard.get('paste')) or drop_tab is not None:
                raise ValueError('The drop destination folder changed; try dragging again')
            raise ValueError('The paste destination folder changed; reopen it and try again')
    name_max = os.pathconf(folder, 'PC_NAME_MAX') if clipboard is not None and operation == 'copy' else None
    rows=[];seen=set();already_there=0
    rename_targets = set()
    for index,item in enumerate(items):
        channel.poll()
        if operation == 'mkdir':
            destination = w.folder_creation_destination(item)
            child = dict(id=str(uuid.uuid4()), operation=operation, destination=str(destination),
                         name=item['name'], folder=item['folder'], folder_identity=item['folder_identity'])
            rows.append((child['id'], batch_id, index, json.dumps(child, ensure_ascii=True), 'queued'))
            continue
        if operation == 'restore_trash':
            from trash_entries import restore_entry
            folder = request.get('restore_folder')
            source = item['path']
            if source in seen:
                raise ValueError('The same item appears more than once')
            seen.add(source)
            child = dict(id=str(uuid.uuid4()), operation=operation, source=source)
            try:
                current, destination, parent = restore_entry(item, folder, request.get('restore_folder_identity'))
            except (OSError, ValueError) as error:
                if len(items) == 1:
                    raise
                child.update(preflight_error=w.task_error_message(error), destination=item.get('original', ''))
            else:
                child.update(destination=str(destination), target_parent_identity=parent,
                             trash_entry=dict(item, trash_directories=current['trash_directories']))
                if folder is not None:
                    child['restore_folder'] = folder
                elif len(items) == 1:
                    child['offer_keep_both'] = True
            rows.append((child['id'], batch_id, index, json.dumps(child, ensure_ascii=True), 'queued'))
            continue
        if operation in ('purge_trash', 'purge_selected_trash'):
            from trash_entries import deletion_entry
            source = item['path']
            if source in seen:
                raise ValueError('The same item appears more than once')
            seen.add(source)
            child = dict(id=str(uuid.uuid4()), operation='purge_trash', source=source)
            try:
                child['trash_entry'] = deletion_entry(item)
            except (OSError, ValueError) as error:
                if operation == 'purge_trash':
                    raise
                child['preflight_error'] = w.task_error_message(error)
            rows.append((child['id'], batch_id, index, json.dumps(child, ensure_ascii=True), 'queued'))
            continue
        source=os.path.abspath(item['source'])
        if source in seen:raise ValueError('The same item appears more than once')
        seen.add(source)
        expected=item.get('source_identity')
        if clipboard is None and not expected:raise ValueError('Refresh the source folder before submitting this batch')
        # This check is repeated at execution; admission does not grant a later
        # replacement of the selected item permission to run.
        if not Path(source).name or '\0' in source:raise ValueError('Invalid source path')
        child=dict(id=str(uuid.uuid4()),operation=operation,source=source,source_identity=expected)
        if in_place is not None:
            original = Path(w.absolute_item(source))
            if original.parent != original_parent:
                raise ValueError('The selected item is no longer in the original folder')
            if batch_rename is None:
                target = copy_path(original, original_name_max)
                child['duplicate'] = True
            else:
                target = Path(w.absolute_item(item['destination']))
                if target.parent != original_parent or not w.valid_entry_name(target.name):
                    raise ValueError('Choose a valid name in the original folder')
                if original_name_max >= 0 and len(os.fsencode(target.name)) > original_name_max:
                    raise ValueError('A new name is too long for the original folder')
                if w.identity(original) != expected:
                    raise ValueError('A selected item changed. Select the files again.')
                if target in rename_targets or w.exists(target):
                    raise ValueError(f'{target.name} would conflict with another item.')
                rename_targets.add(target)
                child['batch_rename'] = True
            child.update(destination=str(target), target_parent_identity=original_identity, target_parent_exact=True)
        elif clipboard is not None:
            target = folder / Path(source).name
            child.update(destination=str(target), target_parent_identity=folder_identity)
            if folder_row or drop_tab is not None:
                child['target_parent_exact'] = True
            if drop_link is not None:
                child['drop_link'] = drop_link
            if drop_tab is not None:
                child['drop_tab'] = drop_tab
            try:
                canonical_source = w.absolute_item(source)
                child['source_identity'] = expected or w.identity(canonical_source)
                if canonical_source == str(target):
                    if operation == 'copy':
                        child['destination'] = str(copy_path(target, name_max))
                    else:
                        child['preflight_error'] = 'The cut item is already in this folder'
                        already_there += 1
            except (OSError, ValueError) as error:
                child['preflight_error'] = str(error)
        elif operation!='trash':
            try:
                child['destination']=w.absolute_item(item['destination'])
                child['target_parent_identity']=w.identity(Path(child['destination']).parent)
            except OSError as error:
                child['destination']=item['destination'];child['preflight_error']=str(error)
        rows.append((child['id'],batch_id,index,json.dumps(child,ensure_ascii=True),'queued'))
    if already_there == len(items):
        raise ValueError('The cut files are already in this folder')
    # Older releases recognize permanent deletion by the stored operation.
    batch_operation = 'purge_trash' if operation == 'purge_selected_trash' else operation
    with connect(directory) as db:
        with transaction(db):
            db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                       (batch_id, time.time_ns(), batch_operation, 'queued'))
            db.executemany('INSERT INTO items VALUES(?,?,?,?,?)',rows)
            if request.get('schedule'):
                reserve_dispatch(db, batch_id, request['parent_pid'])
        channel.emit(event='batch_accepted',batch=summary(db,batch_id))


def cancel(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            value=summary(db,batch_id)
            if value['state'] == 'running':
                db.execute('UPDATE batches SET cancel_requested=1 WHERE id=?', (batch_id,))
            elif value['state'] in ('queued', 'needs_attention', 'partial'):
                finish_cancellation(db, batch_id)
            elif value['state'] != 'cancelled':
                return
        channel.emit(event='batch',batch=summary(db,batch_id))


def item_receipt(directory, item_id):
    try:
        value = json.loads((directory/(item_id+'.json')).read_text())
    except (OSError, ValueError):
        return {}
    return w.present_receipt(value) if isinstance(value, dict) else {}


def can_retry(row, child, receipt, batch_state):
    return bool(batch_state in ('failed', 'partial', 'cancelled', 'needs_attention')
                and row['state'] == receipt.get('state') == 'failed'
                and receipt.get('version') == 2 and receipt.get('id') == row['id']
                and receipt.get('operation') == child.get('operation')
                and receipt.get('mutations') == [] and not receipt.get('published') and not receipt.get('undo_available')
                and (not receipt.get('stage') or receipt.get('stage_removed'))
                and not child.get('preflight_error') and child.get('source_identity')
                and (child['operation'] == 'trash' or child.get('target_parent_identity')))


def retry_item(request, channel, directory):
    original = valid_id(request['target_id'])
    batch_id = valid_id(request['id'])
    with connect(directory) as db:
        with transaction(db):
            row = db.execute('SELECT items.*, batches.state AS batch_state FROM items '
                             'JOIN batches ON items.batch=batches.id WHERE items.id=?', (original,)).fetchone()
            if row is None:
                raise ValueError('The failed item no longer exists.')
            if db.execute('SELECT batch FROM retries WHERE item=?', (original,)).fetchone():
                raise ValueError('This item already has a retry batch. Open Queue to review it.')
            child = json.loads(row['request'])
            if not can_retry(row, child, item_receipt(directory, original), row['batch_state']):
                raise ValueError('This item cannot be retried. Check its result and select the original again if needed.')
            channel.poll()
            child['id'] = str(uuid.uuid4())
            db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',
                       (batch_id, time.time_ns(), child['operation'], 'queued'))
            db.execute('INSERT INTO items(id,batch,position,request,state) VALUES(?,?,?,?,?)',
                       (child['id'], batch_id, 0, json.dumps(child, ensure_ascii=True), 'queued'))
            db.execute('INSERT INTO retries(item,batch) VALUES(?,?)', (original, batch_id))
            if request.get('schedule'):
                reserve_dispatch(db, batch_id, request['parent_pid'])
        channel.emit(event='batch_accepted', batch=summary(db,batch_id))


def resume(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            prune_dispatch(db)
            value=summary(db,batch_id)
            if value['dispatch_order'] is not None:
                raise ValueError('This batch is already scheduled.')
            if (value['cancel_requested'] or value['state'] not in ('queued','running','needs_attention','partial')
                    or not value['remaining']):
                raise ValueError('This batch has no unstarted items to resume')
            for row in db.execute('SELECT id FROM items WHERE batch=? AND state="running"',(batch_id,)).fetchall():
                path=directory/(row['id']+'.json');state='needs_attention'
                try:
                    receipt=json.loads(path.read_text())
                    if receipt['state'] in ('completed','failed','cancelled','skipped','undone','recovered'):state=receipt['state']
                except (OSError,ValueError,KeyError):pass
                db.execute('UPDATE items SET state=? WHERE id=?',(state,row['id']))
            db.execute('UPDATE batches SET state="queued",updated_ns=?,'
                       'message="Only unstarted items will run; interrupted items remain in task history." WHERE id=?',
                       (time.time_ns(), batch_id))
            if request.get('schedule'):
                reserve_dispatch(db, batch_id, request['parent_pid'])
        channel.emit(event='batch_resumed',batch=summary(db,batch_id))


def batch_source_locations(db, batch_id, channel):
    locations = {}
    requests = db.execute('''
        WITH RECURSIVE batch_lineage(id) AS (
            VALUES (?)
            UNION
            SELECT original.batch
            FROM batch_lineage
            JOIN retries ON retries.batch = batch_lineage.id
            JOIN items AS original ON original.id = retries.item
        )
        SELECT items.request
        FROM batch_lineage
        JOIN items ON items.batch = batch_lineage.id
        WHERE NOT EXISTS (SELECT 1 FROM retries WHERE retries.batch = batch_lineage.id)
    ''', (batch_id,))
    # Include settled copies. Their originals are still part of this selection.
    for row in requests:
        channel.poll()
        child = json.loads(row['request'])
        if not (expected := child.get('source_identity')):
            continue
        source = Path(child['source'])
        try:
            source = source.parent.resolve() / source.name
        except (OSError, RuntimeError):
            continue
        original = (source, expected['dev'], expected['ino'])
        for location in (source, *source.parents):
            locations.setdefault(location, []).append(original)
    return locations


def run(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            value=summary(db,batch_id)
            if value['state'] == 'queued':
                db.execute('UPDATE batches SET state="running" WHERE id=?',(batch_id,))
                db.execute('DELETE FROM dispatch WHERE batch=?', (batch_id,))
            elif value['state'] != 'cancelled':
                raise ValueError('This batch is already started; review its history before resuming')
        if value['state'] == 'cancelled':
            # Cancellation can commit between acquiring the lock and starting this transaction.
            channel.emit(event='batch', batch=value)
            return

        def cancel_requested():
            return bool(db.execute('SELECT cancel_requested FROM batches WHERE id=?', (batch_id,)).fetchone()[0])

        sampled = request.get('sample_progress') and value['total'] >= SAMPLED_BATCH_MIN_ITEMS
        remaining = value['remaining']
        protect_batch_sources = value['total'] > 1 or bool(value.get('retry_of'))
        batch_outputs = set()
        conflict_rules = {}
        renamed_sources = {}
        unlinked = {} if (value['operation'] in ('empty_trash', 'purge_trash', 'purge_selected_trash', 'restore_trash')
                          and value['total'] > 1) else None
        if value['operation'] in ('copy', 'move', 'rename') and value['total'] > 1:
            for row in db.execute('SELECT id,request FROM items WHERE batch=? AND state="completed" ORDER BY position',
                                  (batch_id,)):
                child = json.loads(row['request'])
                receipt = item_receipt(directory, row['id'])
                if receipt.get('state') == 'completed' and receipt.get('destination'):
                    batch_outputs.add(receipt['destination'])
                if child.get('batch_rename') and receipt.get('state') == 'completed':
                    source_identity = child['source_identity']
                    key = source_identity['dev'], source_identity['ino']
                    renamed_sources[key] = (source_identity, receipt['output_identity'])
        batch_dirty = False
        latest_task = None
        next_report = 0.0
        next_check = 0.0

        def report_progress(force=False):
            nonlocal batch_dirty, latest_task, next_report
            if not batch_dirty and latest_task is None:
                return
            now = time.monotonic()
            if not force and sampled and now < next_report:
                return
            if batch_dirty:
                channel.emit(event='batch', batch=summary(db, batch_id))
                batch_dirty = False
            if latest_task is not None:
                channel.emit(event='task', task=latest_task)
                latest_task = None
            next_report = now + BATCH_PROGRESS_INTERVAL

        def item_changed():
            nonlocal batch_dirty
            batch_dirty = True
            report_progress()

        def task_progress(task):
            nonlocal latest_task
            latest_task = task
            # Flush the current durable counters before the corresponding prompt.
            report_progress(force=task['state'] == 'waiting_conflict')

        def poll_cancellation():
            nonlocal next_check
            if sampled:
                report_progress()
            now = time.monotonic()
            if now < next_check:
                return False
            next_check = now + .1
            return cancel_requested()

        @cache
        def selected_locations():
            return batch_source_locations(db, batch_id, channel)

        def batch_uses_source(target):
            for source, device, inode in selected_locations().get(Path(target), ()):
                channel.poll()
                try:
                    current = w.identity(source)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if (current['dev'], current['ino']) == (device, inode):
                    return True
            return False

        channel.cancel_check = poll_cancellation
        if sampled:
            channel.task_progress = task_progress
        try:
            while True:
                channel.poll()
                with transaction(db):
                    if cancel_requested():
                        raise w.Cancelled()
                    row=db.execute('SELECT * FROM items WHERE batch=? AND state="queued" ORDER BY position LIMIT 1',(batch_id,)).fetchone()
                    if row is None:
                        state = finished_run_state(summary(db, batch_id))
                        db.execute('UPDATE batches SET state=?,updated_ns=? WHERE id=?',
                                   (state, time.time_ns(), batch_id))
                        return
                    db.execute('UPDATE items SET state="running" WHERE id=?',(row['id'],))
                item_changed()
                remaining -= 1
                child=json.loads(row['request'])
                if child.get('batch_rename'):
                    source_identity = child['source_identity']
                    key = source_identity['dev'], source_identity['ino']
                    # Renaming another selected hard link legitimately updates ctime.
                    if key in renamed_sources and renamed_sources[key][0] == source_identity:
                        child['source_identity'] = renamed_sources[key][1]
                try:
                    task=w.Task(child,channel,directory,conflict_rules=conflict_rules,has_remaining=remaining > 0,
                                batch_uses_source=batch_uses_source if protect_batch_sources else None,
                                batch_outputs=batch_outputs,
                                unlinked=unlinked)
                    if value['total'] > 1:
                        task.value['batch_id'] = batch_id
                    task.execute(child)
                    state=task.value['state']
                    if protect_batch_sources and state == 'completed' and task.value.get('destination'):
                        batch_outputs.add(task.value['destination'])
                    if state == 'completed' and child.get('batch_rename'):
                        renamed_sources[key] = (source_identity, task.value['output_identity'])
                except BaseException as error:
                    # The receipt could not be created or finalized. Stop this batch
                    # so the filesystem and stored locations can be reviewed first.
                    state='needs_attention'
                    channel.emit(event='error',message=w.task_error_message(error))
                with transaction(db):db.execute('UPDATE items SET state=? WHERE id=?',(state,row['id']))
                item_changed()
                if state=='needs_attention':
                    with transaction(db):
                        if cancel_requested() or channel.cancelled:
                            finish_cancellation(db, batch_id)
                        else:
                            db.execute('UPDATE batches SET state="needs_attention" WHERE id=?', (batch_id,))
                    return
        except w.Cancelled:
            with transaction(db):
                finish_cancellation(db, batch_id)
        finally:
            channel.cancel_check = None
            channel.task_progress = None
            batch_dirty = True
            report_progress(force=True)


class ReplacementLinks:
    """Follow exact same-batch Trash renames of a shared original, including partial Undo."""
    def __init__(self, directory, batch_id):
        self.directory = directory
        self.batch_id = valid_id(batch_id)
        self.changes = None
        self.results = set()

    @staticmethod
    def transitions(receipt):
        output, backup = receipt['destination'], receipt['replaced']

        def applied(step, action):
            paths = (output, backup['path']) if action == 'trash' else (backup['path'], output)
            info = step.get('trash_info', {})
            item = info.get('item', {})
            return (step.get('state') == 'applied' and info.get('action') == action
                    and (step['source'], step['destination']) == paths
                    and item.get('path') == backup['path'] and item.get('info') == backup['info']
                    and stat.S_ISREG(step['identity']['mode'])
                    and dict(step['identity'], ctime=step['result_identity']['ctime']) == step['result_identity'])

        inverses = {s.get('action_id'): s for s in receipt.get('recovery_mutations', ())}
        for i, step in enumerate(receipt['mutations']):
            action = step.get('trash_info', {}).get('action')
            if action not in ('trash', 'restore') or not applied(step, action):
                continue
            before, after = step['identity'], step['result_identity']
            # Recovery reverses an interrupted Undo or Redo. Require its exact
            # inverse, including the same item, both paths and the post-move identity.
            inverse = inverses.get(f'inverse-{i}')
            if inverse:
                reverse = 'restore' if action == 'trash' else 'trash'
                if not applied(inverse, reverse) or inverse['identity'] != after:
                    continue
                yield after, inverse['result_identity']
            elif receipt['state'] == 'recovered':
                continue
            yield before, after
            if action == 'trash':
                for stamp in receipt.get('replacement_ctimes', ()):
                    if type(stamp) is int and stamp <= before['ctime']:
                        yield dict(before, ctime=stamp), after

    def record(self, receipt):
        if (self.changes is None or receipt.get('batch_id') != self.batch_id
                or receipt.get('state') not in ('completed', 'undone', 'recovered') or not receipt.get('replaced')):
            return
        for before, after in self.transitions(receipt):
            self.results.add(tuple(sorted(after.items())))
            if before['ctime'] < after['ctime']:
                self.changes[tuple(sorted(before.items()))] = after

    def load(self):
        # Most batches contain no linked replacements. Read the journal only
        # on demand, then extend the chain after each successful move.
        if self.changes is None:
            self.changes = {}
            with connect(self.directory) as db:
                for row in db.execute('SELECT id FROM items WHERE batch=?', (self.batch_id,)):
                    receipt = item_receipt(self.directory, row['id'])
                    if receipt.get('id') == row['id']:
                        self.record(receipt)

    def carry(self, previous, restored):
        # Redo replaces this receipt. Keep only verified links from recorded
        # results that could still be needed by a sibling after a partial Redo.
        self.load()
        return sorted({before['ctime'] for before, _ in self.transitions(previous)
                       if tuple(sorted(before.items())) in self.results and self.current(before) == restored})

    def current(self, expected):
        self.load()
        seen = []
        while (key := tuple(sorted(expected.items()))) in self.changes:
            seen.append(key)
            expected = self.changes[key]
        for key in seen:
            self.changes[key] = expected
        return expected


def undo_batch(request, channel, directory):
    batch_id = valid_id(request['target_id'])
    links = ReplacementLinks(directory, batch_id)
    with connect(directory) as db:
        with transaction(db):
            tracked = db.execute('SELECT id,state FROM items WHERE batch=? '
                                 'AND state IN ("running","needs_attention","completed","undone")', (batch_id,)).fetchall()
            for item in tracked:
                reconcile_item(db, directory, item)
            if not summary(db, batch_id)['can_undo_completed']:
                raise ValueError('Finish or recover this batch before undoing its completed items.')
            items = db.execute('SELECT id,position,state FROM items WHERE batch=? AND state="completed" '
                               'ORDER BY position DESC', (batch_id,)).fetchall()

        # A toolbar gesture is bound to the entire operation advertised in
        # Edit. Queue's explicit "Undo completed" keeps its per-item recovery.
        stack = []
        if latest_id := request.get('latest_id'):
            tasks = w.history(directory)
            if (w.latest_undo(tasks) != latest_id or latest_id not in {item['id'] for item in items}
                    or len(items) != request.get('count')):
                raise ValueError('Task history changed. Review the latest result before undoing.')
            if w.latest_redo(tasks):
                stack = tasks[0]['redo_stack']
            for item in items:
                w.undo(dict(target_id=item['id']), channel, directory, check_only=True, links=links)

        group_id = uuid.uuid4().hex
        # A cross-volume retirement cannot be replayed. Never present a
        # subset of such an operation as a complete Redo.
        if any(item_receipt(directory, item['id']).get('source_trash') for item in items):
            stack = None
        undone = 0
        problem = ''
        for item in items:
            try:
                channel.poll()
                group = dict(batch_id=batch_id, redo_group=group_id, redo_count=undone + 1)
                w.undo(dict(target_id=item['id']), channel, directory, redo_stack=stack, group=group, links=links)
            except w.Cancelled:
                problem = 'Undo cancelled.'
            except Exception as error:
                problem = f'Undo stopped at item {item["position"] + 1}. {error}'
            else:
                undone += 1
            finally:
                with transaction(db):
                    reconcile_item(db, directory, item)
            if problem:
                break

        result = summary(db, batch_id)
        message = f'Undid {undone} ' + ('item.' if undone == 1 else 'items.')
        if problem:
            message += ' ' + problem
        with transaction(db):
            db.execute('UPDATE batches SET state=?,message=?,updated_ns=? WHERE id=?',
                       (settled_state(result), message, time.time_ns(), batch_id))
        channel.emit(event='batch', batch=summary(db, batch_id))


def redo_batch(first, stack, channel, directory):
    """Replay just this Undo, in the original order, under the worker lock."""
    batch_id = valid_id(first['batch_id'])
    links = ReplacementLinks(directory, batch_id)
    with connect(directory) as db:
        rows = db.execute('SELECT id,position,state FROM items WHERE batch=? ORDER BY position',
                          (batch_id,)).fetchall()
        items = []
        for row in rows:
            channel.poll()
            receipt = item_receipt(directory, row['id'])
            if receipt.get('redo_group') != first['redo_group']:
                continue
            if (receipt.get('state') != 'undone' or receipt.get('id') != row['id']
                    or receipt.get('batch_id') != batch_id):
                raise ValueError('Task history changed. Review the latest result before redoing.')
            w.check_redo(receipt, channel, directory, preflight=True, links=links)
            items.append(row)
        if not items or items[0]['id'] != first['id'] or len(items) != first['redo_count']:
            raise ValueError('Task history changed. Review the latest result before redoing.')

        done = 0
        problem = ''
        for index, item in enumerate(items):
            receipt = item_receipt(directory, item['id'])
            remaining = stack + ([items[index + 1]['id']] if index + 1 < len(items) else [])
            try:
                channel.poll()
                if (receipt.get('id') != item['id'] or receipt.get('state') != 'undone'
                        or receipt.get('redo_group') != first['redo_group'] or receipt.get('batch_id') != batch_id):
                    raise ValueError('Task history changed. Review the latest result before redoing.')
                w.redo_item(receipt, remaining, channel, directory, links=links)
            except w.Cancelled:
                problem = 'Redo cancelled.'
            except Exception as error:
                problem = f'Redo stopped at item {item["position"] + 1}. {error}'
            else:
                done += 1
            finally:
                with transaction(db):
                    reconcile_item(db, directory, item)
            if problem:
                break
        message = f'Redid {done} ' + ('item.' if done == 1 else 'items.')
        if problem:
            message += ' ' + problem
        with transaction(db):
            db.execute('UPDATE batches SET state=?,message=?,updated_ns=? WHERE id=?',
                       (settled_state(summary(db, batch_id)), message, time.time_ns(), batch_id))
        channel.emit(event='batch', batch=summary(db, batch_id))


def published_result(receipt):
    if (receipt.get('state') == 'completed'
            and receipt.get('operation') in ('copy', 'move', 'rename', 'mkdir', 'restore_trash')
            and (path := receipt.get('destination')) and (identity := receipt.get('output_identity'))):
        return dict(path=path, identity=identity)


def search_detail_rows(rows, query, review_only, reveal_item, channel, directory):
    needle = normalize('NFC', query.casefold())

    def matches(path):
        return needle in normalize('NFC', display(path).casefold())

    found = []
    for row in rows:
        channel.poll()
        child = json.loads(row['request'])
        if matches(child.get('source', '')) or matches(child.get('destination', '')):
            found.append(row)
        elif not review_only and row['state'] in ('running', 'needs_attention', 'completed', 'undone'):
            result = published_result(item_receipt(directory, row['id']))
            if result and matches(result['path']):
                found.append(row)
    if reveal_item and not any(row['id'] == reveal_item for row in found):
        return rows, ''
    return found, query


def details(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    review_only = request.get('review_only', False)
    if type(review_only) is not bool:
        raise ValueError('The batch details filter is invalid.')
    path_query = request.get('path_query', '')
    if not isinstance(path_query, str) or len(path_query) > DETAILS_QUERY_LIMIT:
        raise ValueError('The batch path search is invalid.')
    path_query = path_query.strip()
    page = request.get('page')
    if ('page' in request and (type(page) is not int or page < 0)) or (path_query and page is None):
        raise ValueError('This batch details page does not exist.')
    reveal_item = valid_id(request['reveal_item']) if 'reveal_item' in request else None
    with connect(directory) as db:
        query = ('SELECT items.*, retries.batch AS retry_batch FROM items '
                 'LEFT JOIN retries ON items.id=retries.item WHERE items.batch=?')
        parameters = (batch_id,)
        # Count and page the same committed queue snapshot while tasks may be
        # finishing in another worker.
        db.execute('BEGIN')
        try:
            value=summary(db,batch_id)
            if retry_of := value.get('retry_of'):
                origin = db.execute('SELECT batch,position FROM items WHERE id=?', (retry_of,)).fetchone()
                if origin is not None:
                    value['retry_origin'] = dict(batch=origin['batch'], page=origin['position'] // DETAILS_PAGE_SIZE)
            focused = (db.execute('SELECT position,state FROM items WHERE batch=? AND id=?',
                                  (batch_id, reveal_item)).fetchone() if reveal_item else None)
            if focused is not None and focused['state'] not in REVIEW_STATES:
                review_only = False
            if review_only:
                query += ' AND items.state IN (?,?)'
                parameters += REVIEW_STATES
            query += ' ORDER BY position'
            matches = sum(value['counts'].get(state, 0) for state in REVIEW_STATES) if review_only else value['total']
            if page is not None and not path_query:
                pages = max(1, (matches + DETAILS_PAGE_SIZE - 1) // DETAILS_PAGE_SIZE)
                if focused is None and not review_only and page >= pages:
                    raise ValueError('This batch details page does not exist.')
                if focused is not None:
                    count = 'SELECT count(*) FROM items WHERE batch=? AND position<?'
                    args = (batch_id, focused['position'])
                    if review_only:
                        count += ' AND state IN (?,?)'
                        args += REVIEW_STATES
                    page = db.execute(count, args).fetchone()[0] // DETAILS_PAGE_SIZE
                page = min(page, pages - 1)
                value.update(page=page, pages=pages, review_only=review_only, matches=matches, path_query='')
                query += ' LIMIT ? OFFSET ?'
                parameters += (DETAILS_PAGE_SIZE, page * DETAILS_PAGE_SIZE)
            rows = db.execute(query, parameters).fetchall()
        finally:
            db.rollback()
        if path_query:
            rows, path_query = search_detail_rows(rows, path_query, review_only, reveal_item if focused else None,
                                                   channel, directory)
            matches = len(rows)
            pages = max(1, (matches + DETAILS_PAGE_SIZE - 1) // DETAILS_PAGE_SIZE)
            if focused is not None:
                page = next(index for index, row in enumerate(rows) if row['id'] == reveal_item) // DETAILS_PAGE_SIZE
            page = min(page, pages - 1)
            value.update(page=page, pages=pages, review_only=review_only, matches=matches, path_query=path_query)
            rows = rows[page * DETAILS_PAGE_SIZE:(page + 1) * DETAILS_PAGE_SIZE]
        items=[]
        for row in rows:
            channel.poll();child=json.loads(row['request']);state=row['state']
            receipt=item_receipt(directory, row['id'])
            actual=receipt.get('state')
            if not review_only and actual in ('completed','failed','cancelled','skipped','undone','recovered','needs_attention'):
                state=actual
            destination = child.get('destination', '')
            result = None if review_only else published_result(receipt)
            if result:
                destination = result['path']
            items.append(dict(id=row['id'],position=row['position'],source=child.get('source',''),destination=destination,
                state=state,message=receipt.get('message',''),undo=receipt.get('undo_available',False) and state=='completed',
                result=result, can_recover=state=='needs_attention'
                and actual not in ('completed','failed','cancelled','skipped','undone','recovered'),
                retry_batch=row['retry_batch'] or '',
                can_retry=not row['retry_batch'] and can_retry(row, child, receipt, value['state'])))
        channel.emit(event='batch_details', request_id=request.get('id'), batch=dict(value, items=items))
