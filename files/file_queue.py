"""Durable batch admission; all file mutations still use v2 Task receipts."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
import uuid

import task_worker as w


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
        db.execute('CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, created INTEGER NOT NULL, operation TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL DEFAULT "")')
        db.execute('CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, batch TEXT NOT NULL REFERENCES batches(id), position INTEGER NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(batch,position))')
        db.execute('CREATE INDEX IF NOT EXISTS items_batch ON items(batch,position)')
        db.execute('CREATE TABLE IF NOT EXISTS retries(item TEXT PRIMARY KEY REFERENCES items(id), batch TEXT NOT NULL UNIQUE REFERENCES batches(id))')
    return db


def valid_id(value):
    if str(uuid.UUID(value))!=value:raise ValueError('Invalid batch ID')
    return value


def summary(db,batch_id):
    row=db.execute('SELECT * FROM batches WHERE id=?',(batch_id,)).fetchone()
    if row is None:raise ValueError('This batch does not exist')
    value=dict(row)
    counts=dict(db.execute('SELECT state,count(*) FROM items WHERE batch=? GROUP BY state',(batch_id,)))
    value.update(total=sum(counts.values()),counts=counts,remaining=counts.get('queued',0),
                 finished=sum(n for state,n in counts.items()if state not in ('queued','running')))
    retry = db.execute('SELECT item FROM retries WHERE batch=?', (batch_id,)).fetchone()
    if retry is not None:
        value['retry_of'] = retry['item']
    return value


def history(directory,idle=False):
    with connect(directory) as db:
        rows=[summary(db,row[0])for row in db.execute('SELECT id FROM batches ORDER BY created DESC,id DESC LIMIT 100').fetchall()]
        if idle:
            for row in rows:
                with transaction(db):
                    for item in db.execute('SELECT id,state FROM items WHERE batch=? AND state IN ("running","needs_attention","completed")',(row['id'],)).fetchall():
                        try:receipt=json.loads((directory/(item['id']+'.json')).read_text())
                        except (OSError,ValueError):continue
                        new=receipt.get('state')
                        if new in ('completed','failed','cancelled','skipped','undone','recovered') and new!=item['state']:
                            db.execute('UPDATE items SET state=? WHERE id=?',(new,item['id']))
                row.update(summary(db,row['id']))
                if row['state'] in ('running','needs_attention','partial','completed'):
                    if row['counts'].get('running') or row['counts'].get('needs_attention'):row['state']='needs_attention'
                    elif row['remaining']:row['state']='needs_attention'
                    elif row['counts'].get('completed')==row['total']:row['state']='completed'
                    elif row['counts'].get('undone')==row['total']:row['state']='undone'
                    else:row['state']='partial'
        return rows


def enqueue(request,channel,directory):
    batch_id=valid_id(request['id']);items=request['items'];operation=request['file_operation']
    if operation not in ('copy','move','rename','trash'):raise ValueError('Unknown batch operation')
    if not 1<=len(items)<=4096:raise ValueError('Select between 1 and 4096 items for one batch')
    if operation=='rename' and len(items)!=1:raise ValueError('Rename one item at a time')
    clipboard = request.get('clipboard_destination')
    if clipboard is not None:
        if operation not in ('copy', 'move'):
            raise ValueError('Clipboard files can only be copied or moved')
        folder_row = clipboard.get('folder_row', False)
        folder_identity = clipboard['identity']
        drop_link = None
        drop_tab = None
        if clipboard.get('tab_drop'):
            drop_tab = dict(path=clipboard['path'], identity=folder_identity)
            folder = w.resolve_drop_tab(drop_tab)
        elif folder_row:
            folder = Path(w.absolute_item(clipboard['path']))
            if link_identity := clipboard.get('link_identity'):
                drop_link = dict(path=str(folder), identity=link_identity)
                folder = w.resolve_drop_link(drop_link)
        else:
            folder = Path(clipboard['path']).resolve(strict=True)
        current = w.identity(folder)
        if not stat.S_ISDIR(current['mode']) or any(current[key] != folder_identity[key] for key in ('dev', 'ino')):
            if folder_row or drop_tab is not None:
                raise ValueError('The drop destination folder changed; try dragging again')
            raise ValueError('The paste destination folder changed; reopen it and try again')
    rows=[];seen=set();already_there=0
    for index,item in enumerate(items):
        channel.poll();source=os.path.abspath(item['source'])
        if source in seen:raise ValueError('The same item appears more than once')
        seen.add(source)
        expected=item.get('source_identity')
        if clipboard is None and not expected:raise ValueError('Refresh the source folder before submitting this batch')
        # This check is repeated at execution; admission does not grant a later
        # replacement of the selected item permission to run.
        if not Path(source).name or '\0' in source:raise ValueError('Invalid source path')
        child=dict(id=str(uuid.uuid4()),operation=operation,source=source,source_identity=expected)
        if clipboard is not None:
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
                        child['destination'] = str(target.with_name(f'{target.stem} copy{target.suffix}'))
                    else:
                        child['preflight_error'] = 'The cut item is already in this folder'
                        already_there += 1
            except OSError as error:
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
    with connect(directory) as db:
        with transaction(db):
            db.execute('INSERT INTO batches(id,created,operation,state) VALUES(?,?,?,?)',(batch_id,time.time_ns(),operation,'queued'))
            db.executemany('INSERT INTO items VALUES(?,?,?,?,?)',rows)
        channel.emit(event='batch_accepted',batch=summary(db,batch_id))


def cancel(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            value=summary(db,batch_id)
            if value['state'] not in ('queued','running','needs_attention','partial'):return
            if value['state']=='running':raise ValueError('Cancel this batch through its active Files window')
            db.execute('UPDATE items SET state="cancelled" WHERE batch=? AND state="queued"',(batch_id,))
            db.execute('UPDATE batches SET state="cancelled" WHERE id=?',(batch_id,))
        channel.emit(event='batch',batch=summary(db,batch_id))


def item_receipt(directory, item_id):
    try:
        value = json.loads((directory/(item_id+'.json')).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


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
        channel.emit(event='batch_accepted', batch=summary(db,batch_id))


def resume(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            value=summary(db,batch_id)
            if value['state'] not in ('queued','running','needs_attention','partial') or not value['remaining']:
                raise ValueError('This batch has no unstarted items to resume')
            for row in db.execute('SELECT id FROM items WHERE batch=? AND state="running"',(batch_id,)).fetchall():
                path=directory/(row['id']+'.json');state='needs_attention'
                try:
                    receipt=json.loads(path.read_text())
                    if receipt['state'] in ('completed','failed','cancelled','skipped','undone','recovered'):state=receipt['state']
                except (OSError,ValueError,KeyError):pass
                db.execute('UPDATE items SET state=? WHERE id=?',(state,row['id']))
            db.execute('UPDATE batches SET state="queued",message="Only unstarted items will run; interrupted items remain in task history." WHERE id=?',(batch_id,))
        channel.emit(event='batch_resumed',batch=summary(db,batch_id))


def run(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        with transaction(db):
            value=summary(db,batch_id)
            if value['state']!='queued':raise ValueError('This batch is already started; review its history before resuming')
            db.execute('UPDATE batches SET state="running" WHERE id=?',(batch_id,))
        try:
            while True:
                channel.poll()
                with transaction(db):
                    row=db.execute('SELECT * FROM items WHERE batch=? AND state="queued" ORDER BY position LIMIT 1',(batch_id,)).fetchone()
                    if row is None:break
                    db.execute('UPDATE items SET state="running" WHERE id=?',(row['id'],))
                channel.emit(event='batch',batch=summary(db,batch_id))
                child=json.loads(row['request']);task=None
                try:
                    task=w.Task(child,channel,directory);task.run(child)
                except BaseException as error:
                    if isinstance(error,w.Cancelled):channel.cancelled=True
                    if task:
                        state='needs_attention' if task.value.get('mutations') else ('cancelled' if isinstance(error,w.Cancelled) else 'failed')
                        task.update(state,message='Cancelled' if isinstance(error,w.Cancelled) else str(error),undo_available=False)
                    else:
                        # An existing child receipt must never be executed again.
                        channel.emit(event='error',message=str(error))
                finally:
                    if task:
                        try:task.cleanup()
                        except BaseException as error:task.update('needs_attention',message='Staging cleanup: '+str(error),undo_available=False)
                state=task.value['state'] if task else 'needs_attention'
                with transaction(db):db.execute('UPDATE items SET state=? WHERE id=?',(state,row['id']))
                channel.emit(event='batch',batch=summary(db,batch_id))
                if state=='needs_attention':
                    with transaction(db):db.execute('UPDATE batches SET state="needs_attention" WHERE id=?',(batch_id,))
                    return
            value=summary(db,batch_id);states=value['counts']
            state='completed' if states.get('completed',0)==value['total'] else ('skipped' if states.get('skipped',0)==value['total'] else ('partial' if states.get('completed') else 'failed'))
            with transaction(db):db.execute('UPDATE batches SET state=? WHERE id=?',(state,batch_id))
        except w.Cancelled:
            with transaction(db):
                db.execute('UPDATE items SET state="cancelled" WHERE batch=? AND state="queued"',(batch_id,))
                db.execute('UPDATE batches SET state="cancelled" WHERE id=?',(batch_id,))
        finally:channel.emit(event='batch',batch=summary(db,batch_id))


def details(request,channel,directory):
    batch_id=valid_id(request['target_id'])
    with connect(directory) as db:
        value=summary(db,batch_id);items=[]
        rows=db.execute('SELECT items.*, retries.batch AS retry_batch FROM items '
                        'LEFT JOIN retries ON items.id=retries.item WHERE items.batch=? ORDER BY position',
                        (batch_id,)).fetchall()
        for row in rows:
            channel.poll();child=json.loads(row['request']);state=row['state']
            receipt=item_receipt(directory, row['id'])
            actual=receipt.get('state')
            if actual in ('completed','failed','cancelled','skipped','undone','recovered','needs_attention'):state=actual
            items.append(dict(id=row['id'],position=row['position'],source=child['source'],destination=child.get('destination',''),
                state=state,message=receipt.get('message',''),undo=receipt.get('undo_available',False) and state=='completed',
                can_recover=state=='needs_attention', retry_batch=row['retry_batch'] or '',
                can_retry=not row['retry_batch'] and can_retry(row, child, receipt, value['state'])))
        channel.emit(event='batch_details',batch=dict(value,items=items))
