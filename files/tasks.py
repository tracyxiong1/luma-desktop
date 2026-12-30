"""Qt state for isolated file workers; filesystem work stays in task_worker.py."""
from datetime import datetime
import json
import os
from pathlib import Path
import stat
import sys
import uuid

from PySide6.QtCore import QByteArray, QObject, Property, QProcess, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication
from file_clipboard import MAX_FILES
from file_clipboard_formats import bind_desktop_item, desktop_binding
from file_names import copy_path
from file_queue import batch_pending
from preview_worker import CONFLICT_TEXT_BYTES
from scan import display, size_label
from task_worker import FOLDER_EXISTS, REQUEST_SIZE_LIMIT, latest_redo, latest_undo, valid_entry_name
from trash_entries import display_name


BATCH_REVIEW_MESSAGE = 'Some batch items need review. Open Queue for individual results.'
READ_ONLY_TASK_REQUESTS = ('history', 'history_page', 'inspect_recovery')


def task_label(source):
    return QGuiApplication.translate('Files', source)


def operation_name(operation):
    return {'mkdir': 'New folder', 'restore_trash': 'Restore from Trash',
            'purge_trash': 'Delete permanently', 'purge_selected_trash': 'Delete selected from Trash',
            'empty_trash': 'Empty Trash'}.get(operation, operation)


def task_text(text):
    return QGuiApplication.translate('FilesTask', text)


def task_operation(operation):
    name = {'undo': 'Undo', 'undo_batch': 'Undo', 'undo_latest': 'Undo',
            'redo_latest': 'Redo'}.get(operation, operation_name(operation))
    return task_text(name[:1].upper() + name[1:])


def can_restore_to(item):
    return bool(item.get('original')) or 'info_identity' not in item


class FileTasks(QObject):
    changed=Signal()
    settled=Signal()
    journalUpdated = Signal(object)
    cancelRestoreFolderPicker = Signal()
    restoreFolderPicked = Signal(str)
    trashItemsChanged = Signal()
    trashSelectionChanged = Signal()
    batchResultRevealed = Signal()
    batchDetailFocusRequested = Signal(str, str)
    conflictTextReady = Signal('QVariantList')

    def __init__(self,browser,clipboard):
        super().__init__(browser)
        self.browser=browser
        self.clipboard=clipboard
        self._drop_hover = None
        self._conflict_reader = None
        self.process=None
        self._task={};self._history=[];self._draft={};self._message='';self.closing=False
        self._history_pages = 1
        self._history_view = None
        self._history_page_request = None
        self._recovery={};self._request_operation='';self._request_target=''
        self._feedback_batch_id = ''
        self._operation = self._operation_result = self._operation_revision = None
        self._decision = self._decision_result = self._decision_revision = None
        self._pasted_item = None
        self._result_selection = None
        self._batch_rename = None
        self._journal_ns = 0
        self._deferred_journal = None
        self._details_request = None
        self._details_all_page = 0
        self._retry_return = None
        self._result_targets = {}
        self._result_lookup = None
        self._result_error = ''
        self._trash_request = None
        self._trash_view = {}
        self._trash_items = []
        self._trash_targets = {}
        self._trash_selection = {}
        self._trash_selection_error = ''
        self._trash_delete_selection = None
        self._trash_empty_request = None
        self._trash_empty_plan = None
        self._trash_restore_to = None
        self._restore_folder_picker = None
        self._queue_view = None
        self._queue_request = None
        self._sidecars={};self._pending=[];self._accepted={};self._cancel_after_accept=set();self._batches=[];self._running_batch=None;self._batch_details={}
        QTimer.singleShot(0,lambda:self.launch(dict(operation='history')))

    def operation_state(self):
        # Only one worker can prompt at a time. Its answer and the latest
        # submission can belong to different batches and navigation revisions.
        revision = self.browser.navigationRevision
        operation = result = None
        if self._operation_revision == revision:
            operation, result = self._operation, self._operation_result
        if self.conflict:
            operation = dict(id=self._request_target, operation=self._task['operation'])
            result = None
        elif self._decision_revision == revision and not operation and not result:
            # Keep a later queued job visible once the dialog closes so that
            # another input cannot claim its completion as a fresh receipt.
            operation = self._decision
        state = dict(operation=operation, result=result)
        if self._decision_revision == revision and self._decision_result:
            # The next batch may have finished before the client's next poll.
            key = 'conflict_result' if result or self.conflict else 'result'
            state[key] = self._decision_result
        return state

    def clear_operation_result(self):
        self._operation_result = None
        self._decision_result = None

    def begin_operation(self, operation, identity=None):
        self._operation_revision = self.browser.navigationRevision
        self._operation = dict(id=identity or str(uuid.uuid4()), operation=operation)
        self.clear_operation_result()
        return self._operation['id']

    def finish_operation(self, identity, code):
        # Admission, the worker and shared journal updates can arrive out of order.
        status = 'success' if code == 'completed' else 'error'
        if self._decision and identity == self._decision['id']:
            self._decision_result = dict(self._decision, status=status, code=code)
            self._decision = None
        elif self._operation and identity == self._operation['id']:
            self._operation_result = dict(self._operation, status=status, code=code)
            self._operation = None

    def reject_operation(self, operation, code):
        self.finish_operation(self.begin_operation(operation), code)

    def finish_batch(self, identity, state, exit_code):
        if exit_code or not state or state == 'running':
            state = 'worker_error'
        elif state == 'failed' and self._task.get('message') == FOLDER_EXISTS:
            state = 'already_exists'
        self.finish_operation(identity, state)

    @Property(bool,notify=changed)
    def busy(self):
        return (self.process is not None or bool(self._sidecars) or bool(self._pending)
                or self.trashRestoreBrowsing)

    @Property(bool, notify=changed)
    def showProgress(self):
        # Reading the journal at startup still serializes task requests, but
        # it isn't a user operation and has no useful progress or cancellation.
        if self.process is not None and self._request_operation == 'history':
            return bool(self._pending or self._sidecars or self.trashRestoreBrowsing)
        return self.busy

    @Property(bool,notify=changed)
    def mutating(self):return bool(self._pending) or any(op in ('enqueue_batch','retry_batch_item')for op in self._sidecars.values()) or (self.process is not None and self._request_operation not in READ_ONLY_TASK_REQUESTS)

    @Property('QVariantMap',notify=changed)
    def recoveryPlan(self):
        return dict(target_id=self._recovery.get('target_id',''),can_apply=self._recovery.get('can_apply',False),
                    message=display(self._recovery.get('message','')),
                    actions=[display(a['label']) for a in self._recovery.get('actions',[])])

    @Property('QVariantList',notify=changed)
    def batches(self):
        return self.batch_rows(self._batches)

    @staticmethod
    def batch_rows(batches):
        return [dict(row, operation_name=operation_name(row['operation']),
                     can_resume=row['state'] in ('queued','needs_attention','partial') and row['remaining']>0
                     and row.get('dispatch_order') is None)
                for row in batches]

    def queue_rows(self):
        if self._queue_view is None or self._queue_view['page'] == 0:
            return self._batches
        latest = {row['id']: row for row in self._batches}
        older = self._queue_view['batches']
        pending = [row for row in latest.values() if batch_pending(row)]
        pending.extend(row for row in older if row['id'] not in latest and batch_pending(row))
        settled = [latest.get(row['id'], row) for row in older if not batch_pending(row)]
        return pending + [row for row in settled if not batch_pending(row)]

    @Property('QVariantMap', notify=changed)
    def queueView(self):
        view = self._queue_view or {'page': 0, 'pages': 1}
        return dict(page=view['page'], pages=view['pages'], loading=self._queue_request is not None,
                    batches=self.batch_rows(self.queue_rows()))

    @Property('QVariantMap',notify=changed)
    def batchDetails(self):return self._batch_details

    @Property(bool, notify=changed)
    def batchDetailsLoading(self):
        return self._details_request is not None

    @Property(bool, notify=changed)
    def batchResultPending(self):
        return self._result_lookup is not None

    @Property(str, notify=changed)
    def batchResultError(self):
        return self._result_error

    @Slot(str)
    def reviewBatch(self, batch_id):
        if not self.closing:
            def opened():
                self._details_all_page = 0
                self._retry_return = None

            self.request_batch_page(batch_id, 0, on_opened=opened)

    @Slot(int)
    def showBatchPage(self, page):
        batch = self._batch_details
        if (batch and not self.closing and self._details_request is None
                and 0 <= page < batch['pages'] and page != batch['page']):
            self.request_batch_page(batch['id'], page, review_only=batch['review_only'], path_query=batch['path_query'])

    @Slot(str)
    def searchBatchPaths(self, query):
        batch = self._batch_details
        query = query.strip()
        if self.closing or not batch or self._details_request is not None or query == batch['path_query']:
            return

        def opened():
            self._details_all_page = 0

        self.request_batch_page(batch['id'], 0, review_only=batch['review_only'], path_query=query, on_opened=opened)

    @Slot()
    def toggleBatchReviewFilter(self):
        batch = self._batch_details
        if self.closing or not batch or self._details_request is not None:
            return
        if batch['review_only']:
            self.request_batch_page(batch['id'], self._details_all_page, path_query=batch['path_query'])
        else:
            self._details_all_page = batch['page']
            self.request_batch_page(batch['id'], 0, review_only=True, path_query=batch['path_query'])

    @Slot(str)
    def showBatchRetry(self, item_id):
        if self.closing or self._details_request is not None:
            return
        batch = self._batch_details
        retry = next((row['retry_batch'] for row in batch.get('items', []) if row['id'] == item_id), '')
        if not retry:
            return
        context = dict(retry=retry, batch=batch['id'], review_only=batch['review_only'],
                       all_page=self._details_all_page, path_query=batch['path_query'])

        def opened():
            self._retry_return = context
            self._details_all_page = 0

        self.request_batch_page(retry, 0, on_opened=opened)

    @Slot()
    def showRetryOrigin(self):
        batch = self._batch_details
        if self.closing or self._details_request is not None or not (origin := batch.get('retry_origin')):
            return
        context = self._retry_return
        if context and context['retry'] == batch['id'] and context['batch'] == origin['batch']:
            review_only, all_page, path_query = context['review_only'], context['all_page'], context['path_query']
        else:
            review_only, all_page, path_query = False, origin['page'], ''

        def opened():
            self._details_all_page = all_page if self._batch_details['path_query'] == path_query else origin['page']
            self._retry_return = None

        self.request_batch_page(origin['batch'], origin['page'], review_only=review_only, path_query=path_query,
                                reveal_item=batch['retry_of'], on_opened=opened)

    def request_batch_page(self, batch_id, page, *, review_only=False, path_query='', reveal_item='', on_opened=None):
        self.cancel_result_lookup()
        request_id = str(uuid.uuid4())
        self._details_request = request_id

        def returned(events):
            if self._details_request == request_id:
                self._details_request = None
                if any(event.get('event') == 'batch_details' and event.get('request_id') == request_id for event in events):
                    if on_opened is not None:
                        on_opened()
                    if reveal_item:
                        self.batchDetailFocusRequested.emit(batch_id, reveal_item)

        request = dict(operation='batch_details', id=request_id, target_id=batch_id, page=page,
                       review_only=review_only, path_query=path_query)
        if reveal_item:
            request['reveal_item'] = reveal_item
        self.sidecar(request, returned)

    @Slot()
    def dismissBatch(self):
        self._details_request = None
        self._retry_return = None
        self._batch_details = {}
        self._result_targets.clear()
        self.cancel_result_lookup()
        self.changed.emit()

    def cancel_result_lookup(self):
        lookup, self._result_lookup = self._result_lookup, None
        self._result_error = ''
        if lookup is not None:
            self.browser.cancel_task_result(lookup)

    @Slot(str)
    def showBatchResult(self, item_id):
        if self.closing or self._details_request is not None or self._result_lookup is not None:
            return
        if not (target := self._result_targets.get(item_id)):
            return

        def completed(error):
            if self._result_lookup is not completed:
                return
            self._result_lookup = None
            self._result_error = error
            if error:
                self.changed.emit()
            else:
                self.dismissBatch()
                self.batchResultRevealed.emit()

        self._result_lookup = completed
        self._result_error = ''
        if self.browser.reveal_task_result(target['path'], target['identity'], completed):
            self.changed.emit()
        else:
            completed(task_label('The task result could not be located.'))

    @Property('QVariantMap', notify=changed)
    def trashView(self):
        return dict(self._trash_view, loading=self._trash_request is not None or self._trash_empty_request is not None)

    @Property('QVariantList', notify=trashItemsChanged)
    def trashItems(self):
        return self._trash_items

    @Slot(int, str)
    def showTrashPage(self, page, query=''):
        if self.closing or self.trashView['loading'] or page < 0 or len(query) > 256:
            return
        request = self._trash_request = str(uuid.uuid4())

        def returned(events):
            if self._trash_request != request:
                return
            self._trash_request = None
            snapshot = next((event for event in events if event.get('event') == 'trash_page'
                             and event['request_id'] == request), None)
            self._trash_targets.clear()
            if snapshot is None:
                self._trash_view = dict(query=query, error='Trash could not be read. Refresh to try again.')
                self._trash_items = []
                self.trashItemsChanged.emit()
                self.trashSelectionChanged.emit()
                return
            rows = []
            for position, item in enumerate(snapshot['items']):
                item_id = str(uuid.uuid4())
                original = item.get('original', '')
                self._trash_targets[item_id] = item
                key = item['path']
                if key in self._trash_selection and self._trash_selection[key] != item:
                    del self._trash_selection[key]
                rows.append(dict(id=item_id, position=position, name=display_name(item),
                                 location=display(original), deleted=item.get('deletion', ''),
                                 can_restore=bool(original),
                                 can_restore_to=can_restore_to(item)))
            self._trash_view = dict(query=query, page=snapshot['page'], pages=snapshot['pages'], total=snapshot['total'])
            self._trash_items = rows
            self.trashItemsChanged.emit()
            self.trashSelectionChanged.emit()

        self.sidecar(dict(operation='trash_page', id=request, page=page, query=query), returned)

    @Slot()
    def dismissTrash(self):
        self._trash_request = None
        self.discardEmptyTrash()
        self.discardRestoreTrashTo()
        self.discardDeleteTrashSelection()
        self._trash_view = {}
        self._trash_items = []
        self._trash_targets.clear()
        self._trash_selection.clear()
        self._trash_selection_error = ''
        self.trashItemsChanged.emit()
        self.trashSelectionChanged.emit()
        self.changed.emit()

    @Property('QVariantMap', notify=trashSelectionChanged)
    def trashSelection(self):
        return dict(ids=[item_id for item_id, item in self._trash_targets.items()
                         if item['path'] in self._trash_selection],
                    count=len(self._trash_selection), limit=MAX_FILES,
                    original=all(item.get('original') for item in self._trash_selection.values()),
                    alternate=all(can_restore_to(item) for item in self._trash_selection.values()),
                    error=self._trash_selection_error)

    @Slot(str, bool)
    def selectTrashItem(self, item_id, selected):
        item = self._trash_targets.get(item_id)
        if self.closing or self.trashView['loading'] or not item:
            return
        if selected and len(self._trash_selection) < MAX_FILES:
            self._trash_selection[item['path']] = item
        elif not selected:
            self._trash_selection.pop(item['path'], None)
        self._trash_selection_error = ''
        self.trashSelectionChanged.emit()

    def trash_batch_request(self, operation, items, size_error, **options):
        request = dict(operation='enqueue_batch', file_operation=operation, items=list(items), **options)
        framed = dict(request, id=str(uuid.UUID(int=0)), parent_pid=os.getpid(), schedule=True)
        if len(json.dumps(framed, ensure_ascii=True)) + 1 > REQUEST_SIZE_LIMIT:
            self._trash_selection_error = size_error
            self.trashSelectionChanged.emit()
            return None
        return request

    def submit_trash_restore(self, items, **options):
        request = self.trash_batch_request('restore_trash', items, 'Select fewer items to restore in one batch.', **options)
        if not request:
            return False
        self._message = ''
        self.admit_batch(request, None)
        return True

    @Slot(result=bool)
    def restoreSelectedTrash(self):
        if (self.closing or self.trashView['loading'] or not self._trash_selection
                or not self.trashSelection['original']):
            return False
        return self.submit_trash_restore(self._trash_selection.values())

    @Slot(str, result=bool)
    def restoreTrashItem(self, item_id):
        if (self.closing or self._trash_request is not None
                or not (item := self._trash_targets.get(item_id)) or not item.get('original')):
            return False
        self._message = ''
        self.enqueue('restore_trash', [item])
        return True

    @Slot(str, result=bool)
    def prepareRestoreTrashTo(self, item_id):
        item = self._trash_targets.get(item_id)
        if (self.closing or self.trashView['loading'] or self.trashRestoreBrowsing or not item
                or not can_restore_to(item)):
            return False
        tab = self.browser.current
        self._trash_restore_to = (item,), tab.path, tab.directory_identity
        return True

    @Slot(result=bool)
    def prepareRestoreTrashSelectionTo(self):
        if (self.closing or self.trashView['loading'] or self.trashRestoreBrowsing
                or not self._trash_selection or not self.trashSelection['alternate']):
            return False
        tab = self.browser.current
        self._trash_restore_to = tuple(self._trash_selection.values()), tab.path, tab.directory_identity
        return True

    @Slot(result=str)
    def restoreTrashFolder(self):
        return display(self._trash_restore_to[1]) if self._trash_restore_to else ''

    @Slot(str, result=bool)
    def validRestoreTrashFolder(self, folder):
        return os.path.isabs(folder) and '\0' not in folder

    @Slot()
    def discardRestoreTrashTo(self):
        self._trash_restore_to = None
        if self.trashRestoreBrowsing:
            self.cancelRestoreFolderPicker.emit()

    @Property(bool, notify=changed)
    def trashRestoreBrowsing(self):
        return self._restore_folder_picker is not None

    def begin_restore_folder_picker(self, folder):
        if self.closing or not self._trash_restore_to or self.trashRestoreBrowsing:
            return None
        self._restore_folder_picker = self._trash_restore_to
        self.changed.emit()
        initial = self._restore_folder_picker[1]
        return folder if self.validRestoreTrashFolder(folder) and folder != display(initial) else initial

    def finish_restore_folder_picker(self, selection):
        pending, self._restore_folder_picker = self._restore_folder_picker, None
        if selection and pending and pending is self._trash_restore_to and not self.closing:
            folder = selection['path']
            self._trash_restore_to = pending[0], folder, selection['identity']
            self.restoreFolderPicked.emit(display(folder))
        self.changed.emit()
        self.settled.emit()

    @Slot(str, result=bool)
    def restoreTrashTo(self, folder):
        if (self.closing or self.trashView['loading'] or self.trashRestoreBrowsing or not self._trash_restore_to
                or not self.validRestoreTrashFolder(folder)):
            return False
        items, initial, identity = self._trash_restore_to
        options = dict(restore_folder=folder)
        if folder == display(initial):
            options.update(restore_folder=initial, restore_folder_identity=identity)
        submitted = self.submit_trash_restore(items, **options)
        self.discardRestoreTrashTo()
        return submitted

    @Slot(str, result=bool)
    def deleteTrashItem(self, item_id):
        if self.closing or self._trash_request is not None or not (item := self._trash_targets.get(item_id)):
            return False
        self._message = ''
        self.enqueue('purge_trash', [item])
        return True

    @Slot(result=int)
    def prepareDeleteTrashSelection(self):
        if self.closing or self.trashView['loading'] or not self._trash_selection or self._trash_delete_selection:
            return 0
        self._trash_delete_selection = self.trash_batch_request(
            'purge_selected_trash', self._trash_selection.values(), 'Select fewer items to delete in one batch.')
        return len(self._trash_delete_selection['items']) if self._trash_delete_selection else 0

    @Slot()
    def discardDeleteTrashSelection(self):
        self._trash_delete_selection = None

    @Slot(result=bool)
    def deleteSelectedTrash(self):
        if self.closing or not self._trash_delete_selection:
            return False
        request, self._trash_delete_selection = self._trash_delete_selection, None
        self._message = ''
        self.admit_batch(request, None)
        return True

    @Property(int, notify=changed)
    def trashEmptyCount(self):
        return self._trash_empty_plan['count'] if self._trash_empty_plan else 0

    @Slot()
    def prepareEmptyTrash(self):
        if self.closing or self.trashView['loading'] or self._trash_view.get('query') or self._trash_empty_plan:
            return
        request = self._trash_empty_request = str(uuid.uuid4())

        def returned(events):
            plan = next((event for event in events if event.get('event') == 'empty_trash_plan'
                         and event['plan_id'] == request), None)
            if self._trash_empty_request != request or self.closing:
                if plan and plan['count']:
                    self.sidecar(dict(operation='discard_empty_trash', target_id=request))
                return
            self._trash_empty_request = None
            if plan and plan['count']:
                self._trash_empty_plan = plan
            elif plan:
                self.showTrashPage(0)
            else:
                self._trash_view['error'] = 'Trash could not be prepared. Refresh to try again.'

        self.sidecar(dict(operation='prepare_empty_trash', id=request), returned)

    @Slot()
    def discardEmptyTrash(self):
        self._trash_empty_request = None
        plan, self._trash_empty_plan = self._trash_empty_plan, None
        if plan:
            self.sidecar(dict(operation='discard_empty_trash', target_id=plan['plan_id']))

    @Slot(result=bool)
    def emptyTrash(self):
        if self.closing or not self._trash_empty_plan:
            return False
        plan, self._trash_empty_plan = self._trash_empty_plan, None
        self._message = ''

        def admitted(accepted):
            if not accepted:
                self.sidecar(dict(operation='discard_empty_trash', target_id=plan['plan_id']))

        self.admit_batch(dict(operation='enqueue_batch', file_operation='empty_trash', trash_plan=plan['plan_id']),
                         admitted)
        return True

    @Property(int,notify=changed)
    def queuedCount(self):return len(self._pending)

    @Property(str,notify=changed)
    def message(self):return display(self._message)

    @Property(str,notify=changed)
    def state(self):return self._task.get('state','')

    @Property(str,notify=changed)
    def progress(self):
        if not self._task:
            return ''
        operation = task_operation(self._task.get('operation', ''))
        if self.conflict:
            return task_text('{operation} paused. Waiting for your choice.').format(operation=operation)
        total = self._task.get('bytes_total', 0)
        status = operation + ' · ' + task_text(self.state.replace('_', ' '))
        if total:
            status += ' · ' + task_text('{done} / {total} bytes').format(
                done=self._task.get('bytes_done', 0), total=total)
        return status

    @Property(str, notify=changed)
    def taskAnnouncement(self):
        if self.closing:
            return ''
        batch = None
        if self._feedback_batch_id:
            batch = next((row for row in self._batches if row['id'] == self._feedback_batch_id), None)
        if self.process is not None and self._request_operation == 'run_batch':
            if batch and batch['total'] > 1:
                # Retain the processed count for the progress bar while the
                # visible footer describes the current item's conflict.
                return task_text('{operation} batch. {finished} of {total} processed.').format(
                    operation=task_operation(batch['operation']), finished=batch['finished'], total=batch['total'])
            if self.conflict:
                return self.progress
            operation = task_operation(self._task.get('operation', ''))
            return task_text('{operation} in progress.').format(operation=operation) if operation else ''
        if self.mutating:
            return ''
        if batch:
            operation = task_operation(batch['operation'])
            if batch['total'] > 1 and batch['state'] in ('completed', 'partial', 'failed', 'skipped', 'cancelled', 'needs_attention'):
                counts = batch['counts']
                labels = (('completed', '{count} completed'), ('skipped', '{count} skipped'), ('failed', '{count} failed'),
                          ('cancelled', '{count} cancelled'), ('needs_attention', '{count} awaiting review'),
                          ('queued', '{count} unstarted'), ('recovered', '{count} recovered'), ('undone', '{count} undone'))
                outcomes = task_text(', ').join(task_text(label).format(count=counts[state])
                                                for state, label in labels if counts.get(state))
                if outcomes:
                    summary = task_text('{operation} batch. {outcomes}.').format(operation=operation, outcomes=outcomes)
                    if self.message not in ('', BATCH_REVIEW_MESSAGE, display(self._task.get('message', ''))):
                        summary += ' ' + task_label(self.message)
                    return summary
            if batch['state'] == 'cancelled' and self.message in ('', 'Cancelled'):
                return task_text('{operation} cancelled.').format(operation=operation)
            if batch['state'] == 'completed' and not self.message:
                if (batch['operation'] == 'copy' and batch['total'] == 1
                        and self._task.get('state') == 'completed' and self._task.get('destination')
                        and self._task.get('id') == self._pasted_item):
                    label = ('Merged “{name}”.' if self._task.get('merged') else
                             'Replaced “{name}”.' if self._task.get('replaced') else 'Created “{name}”.')
                    return QGuiApplication.translate('Files', label).format(name=display(Path(self._task['destination']).name))
                return task_text('{operation} completed.').format(operation=operation)
        return task_label(self.message)

    @Property(float,notify=changed)
    def fraction(self):return min(1,self._task.get('bytes_done',0)/max(1,self._task.get('bytes_total',0)))

    @Property(bool,notify=changed)
    def indeterminate(self):return not self._task.get('bytes_total',0)

    @Property(bool,notify=changed)
    def conflict(self):return self.process is not None and self._request_operation=='run_batch' and self.state=='waiting_conflict'

    @Property(str, notify=changed)
    def conflictItemId(self):
        return self._task['id'] if self.conflict else ''

    @Property(str,notify=changed)
    def conflictName(self):return display(self._task.get('conflict',{}).get('name',''))

    @Property(str, notify=changed)
    def conflictOperation(self):
        return self._task.get('operation', '') if self.conflict else ''

    @Property('QVariantList', notify=changed)
    def conflictFiles(self):
        if not self.conflict:
            return []
        conflict = self._task['conflict']
        files = []
        for side, path in (('incoming', self._task['source']), ('existing', conflict['path'])):
            entry = conflict[side]
            mode = entry['mode']
            size = (size_label(entry['size']) if stat.S_ISREG(mode)
                    else QGuiApplication.translate('FilesKind', 'Folder') if stat.S_ISDIR(mode)
                    else QGuiApplication.translate('Files', 'Link' if stat.S_ISLNK(mode) else 'Other'))
            try:
                modified = datetime.fromtimestamp(entry['mtime'] // 1_000_000_000).strftime('%Y-%m-%d %H:%M:%S')
            except (OverflowError, OSError, ValueError):
                modified = '—'
            details = f'{size}  ·  {modified}'
            if (count := conflict.get(side + '_count')) is not None:
                items = QGuiApplication.translate('Files', '1 item' if count == 1 else '{total} items')
                summary = [size, items.format(total=count)]
                if side + '_bytes' in conflict:
                    summary.append(size_label(conflict[side + '_bytes']))
                date = QGuiApplication.translate('Files', 'Modified %1').replace('%1', modified)
                details = '  ·  '.join(summary) + '\n' + date
            files.append(dict(path=self.browser.location_label(path), details=details,
                              folder=stat.S_ISDIR(mode)))
        return files

    @Property(bool, notify=changed)
    def conflictBatch(self):
        return self.conflict and any(row['id'] == self._request_target and row['total'] > 1
                                     for row in self._batches)

    @Property(bool, notify=changed)
    def conflictCanPreview(self):
        conflict = self._task.get('conflict', {})
        return self.conflict and all(stat.S_ISREG(item['mode']) and item['size'] <= CONFLICT_TEXT_BYTES
                                     for item in (conflict['incoming'], conflict['existing']))

    @Slot(bool)
    def previewConflict(self, show):
        if self._conflict_reader:
            self._conflict_reader.kill()
            self._conflict_reader = None
        if self.closing or not show or not self.conflictCanPreview:
            return
        # Keep the preview out of task receipts, diagnostic snapshots and the
        # mutating worker. Its existing timeout must not hold up a user choice.
        reader = self._conflict_reader = QProcess(self)
        item_id = self.conflictItemId
        conflict = self._task['conflict']

        def complete(value, error):
            if self._conflict_reader is reader:
                self._conflict_reader = None
                if item_id == self.conflictItemId and not self.closing:
                    self.conflictTextReady.emit(value.get('texts', []) if not error else [])

        row = dict(_path=self._task['source'], _identity=conflict['incoming'])
        other = dict(path=conflict['path'], identity=conflict['existing'])
        self.browser.preview.launch_worker(reader, row, dict(compare_with=other), complete)

    @Property(bool, notify=changed)
    def conflictCanReplace(self):
        return self.conflict and self._task.get('conflict', {}).get('can_replace', True)

    @Property(bool, notify=changed)
    def conflictCanMerge(self):
        return self.conflict and self._task['conflict'].get('can_merge', False)

    @Property(str, notify=changed)
    def conflictMergeError(self):
        return self._task.get('conflict', {}).get('merge_error', '')

    @Property(str, notify=changed)
    def conflictReplaceError(self):
        return self._task.get('conflict', {}).get('replace_error', '')

    @Property(bool, notify=changed)
    def conflictCanApplyRemaining(self):
        return self.conflict and self._task.get('conflict', {}).get('can_apply_remaining', False)

    def _undo_target(self):
        if not self.busy and not self.closing:
            return latest_undo(self._history)

    @Property(bool, notify=changed)
    def canUndo(self):
        return self._undo_target() is not None

    @Property(str, notify=changed)
    def undoLabel(self):
        task_id = self._undo_target()
        if not task_id:
            return ''
        # Use the committed destination (including Keep both's suffix), not
        # the current selection or the name proposed before resolving a conflict.
        task = next(row for row in self._history if row['id'] == task_id)
        return self._history_label(task)

    def _redo_target(self):
        if not self.busy and not self.closing:
            return latest_redo(self._history)

    @Property(bool, notify=changed)
    def canRedo(self):
        return self._redo_target() is not None

    @Property(str, notify=changed)
    def redoLabel(self):
        task = self._redo_target()
        return self._history_label(task, redo=True) if task else ''

    @Property(str, notify=changed)
    def redoBatchId(self):
        task = self._redo_target()
        return task['batch_id'] if task and task.get('redo_group') else ''

    def _undo_count(self, task):
        batch_id = task.get('batch_id')
        if batch_id and task['operation'] in ('copy', 'move', 'rename', 'trash'):
            return next((b['counts']['completed'] for b in self._batches
                         if b['id'] == batch_id and b['can_undo_completed']), 1)
        return 1

    def _history_label(self, task, redo=False):
        operation = task['operation']
        count = task.get('redo_count', 1) if redo else self._undo_count(task)
        if count > 1:
            label = {'copy': 'Undo Copy of {count} Items', 'move': 'Undo Move of {count} Items',
                     'rename': 'Undo Rename of {count} Items',
                     'trash': 'Undo Move of {count} Items to Trash'}[operation]
            if redo:
                label = label.replace('Undo', 'Redo', 1)
            return QGuiApplication.translate('Files', label).format(count=count)
        path = task['source'] if operation == 'trash' else task['destination']
        name = display(Path(path).name)
        if len(name) > 36:
            name = name[:17] + '…' + name[-18:]
        label = {
            'copy': 'Undo Copy “{name}”',
            'move': 'Undo Move “{name}”',
            'rename': 'Undo Rename “{name}”',
            'mkdir': 'Undo New Folder “{name}”',
            'trash': 'Undo Move to Trash “{name}”',
            'restore_trash': 'Undo Restore “{name}”',
        }.get(operation, 'Undo “{name}”')
        if task.get('replaced'):
            label = 'Undo Merge “{name}”' if task.get('merged') else 'Undo Replace “{name}”'
        if redo:
            label = label.replace('Undo', 'Redo', 1)
        return QGuiApplication.translate('Files', label).format(name=name)

    def _history_result(self, context, redo):
        task = self._task
        operation = task['operation']
        name = Path(task['source'] if operation == 'trash' else task['destination']).name
        entry = None
        if task.get('replaced'):
            name = Path(task['destination']).name
            if redo:
                message = 'Merged “{name}”.' if task.get('merged') else 'Replaced “{name}”.'
                entry = task['destination'], task['output_identity']
            else:
                message = 'Restored original “{name}”.'
                entry = task['destination'], task['mutations'][-1]['result_identity']
        elif redo:
            message = {'copy': 'Copied “{name}”.', 'mkdir': 'Created “{name}”.',
                       'rename': 'Renamed to “{name}”.', 'move': 'Moved “{name}”.',
                       'trash': 'Moved “{name}” to Trash.'}[operation]
            if operation != 'trash':
                entry = task['destination'], task['output_identity']
        elif operation in ('rename', 'move', 'trash'):
            name = Path(task['source']).name
            message = 'Renamed back to “{name}”.' if operation == 'rename' else 'Restored “{name}”.'
            step = task['mutations'][task['undo_start']]
            entry = step['destination'], step['result_identity']
        else:
            message = {'copy': 'Undid copy of “{name}”.', 'mkdir': 'Undid creation of “{name}”.',
                       'restore_trash': 'Moved “{name}” to Trash.'}.get(operation, 'Undid “{name}”.')
        self._message = QGuiApplication.translate('Files', message).format(name=name)
        if entry and Path(entry[0]).parent == Path(self.browser.current.path):
            self.browser.follow_task_entry(context, Path(entry[0]).name, entry[1])

    @Property('QVariantList',notify=changed)
    def history(self):
        return self.display_history(self._history)

    @Property('QVariantMap', notify=changed)
    def historyView(self):
        if self._history_view is None:
            return dict(page=0, pages=self._history_pages, items=self.history)
        return dict(page=self._history_view['page'], pages=self._history_pages,
                    items=self.display_history(self._history_view['tasks']))

    @staticmethod
    def display_history(tasks):
        return [dict(id=t['id'],operation=operation_name(t['operation']),state=t['state'],source=display(t.get('source') or ''),
                     destination=display(t.get('destination') or ''),undo=t.get('undo_available',False),message=display(t.get('message','')),can_recover=t['state']=='needs_attention',
                     recovery=('\n'.join(display(step['source'])+' → '+display(step['destination']) for step in t.get('mutations',[])+t.get('recovery_mutations',[])) + ('\nStaging: '+display(t['stage']) if t.get('stage') and not t.get('stage_removed') else '')) if t['state']=='needs_attention' else '')
                for t in tasks]

    @Property(str,notify=changed)
    def draftName(self):
        if self._draft.get('operation') == 'mkdir':
            return display(self._draft['folder'])
        if self.draftBatch:
            return str(len(self._draft['items']))+' selected items'
        return display(Path(self._draft.get('source','')).name)

    @Property(bool,notify=changed)
    def draftBatch(self):return len(self._draft.get('items',[]))>1

    @Property(str,notify=changed)
    def suggestion(self):
        source=self._draft.get('source','')
        if self._draft.get('operation') == 'mkdir':return 'New Folder'
        if self.draftBatch:return display(self._draft['folder'])
        path=Path(source)
        if self._draft.get('operation') == 'rename':
            # The visible label can contain escape sequences or replacement characters.
            # Start with an empty editor when it cannot represent the original name.
            return path.name if display(path.name) == path.name else ''
        return display(self._draft.get('suggested_destination', ''))

    @Property(int, notify=changed)
    def renameSelectionEnd(self):
        if self._draft.get('operation') != 'rename':
            return 0
        name = self.suggestion
        mode = self._draft['items'][0]['source_identity']['mode']
        stem = name if stat.S_ISDIR(mode) else Path(name).stem
        return len(stem.encode('utf-16-le')) // 2

    @Slot(str,result=bool)
    def prepare(self,operation):
        if self.closing:return False
        tab = self.browser.current
        if operation == 'mkdir':
            if not self.browser.canCreateFolder:return False
            self._draft = dict(operation=operation, folder=tab.path, folder_identity=tab.directory_identity)
        else:
            items=self.selected_items(operation)
            if not items:return False
            self._draft=dict(operation=operation,source=items[0]['source'],items=items,folder=tab.path)
            if operation in ('copy', 'move') and len(items) == 1:
                try:
                    path = copy_path(Path(items[0]['source']), tab.name_max)
                except ValueError:
                    pass  # Leave the destination editable for an unusually short limit.
                else:
                    self._draft['suggested_destination'] = str(path)
        self.clear_operation_result()
        self._message='';self.changed.emit();return True

    @Slot(str, result=bool)
    def validEntryName(self, name):
        return valid_entry_name(name)

    def selected_items(self, operation='copy'):
        rows=[r for r in self.browser.current.rows if r['_name'] in self.browser.current.selection]
        if not rows:return []
        if len(rows)>MAX_FILES:
            self._message=f'Select at most {MAX_FILES} items per batch.';self.changed.emit();return []
        if operation=='rename' and len(rows)!=1:
            self._message='Rename one item at a time.';self.changed.emit();return []
        if any(not row.get('_identity')for row in rows):
            self._message='Refresh this folder and select the items again.';self.changed.emit();return []
        return [dict(source=row['_path'],source_identity=row['_identity']) for row in rows]

    @Slot()
    def copyFiles(self):
        self.publishFiles('copy')

    @Slot()
    def duplicateFiles(self):
        if self.closing:
            return
        tab = self.browser.current
        folder = self.paste_target(tab, -1)
        if folder is not None and (items := self.selected_items()):
            self.enqueue('copy', items, duplicate_folder=folder)

    @Slot(result=bool)
    def prepareBatchRename(self):
        if self.closing or self.browser.selectedCount < 2:
            return False
        tab = self.browser.current
        folder = self.paste_target(tab, -1)
        if folder is None or not (items := self.selected_items()):
            return False
        names = tab.rows if tab.unfiltered_rows is None else tab.unfiltered_rows
        self._batch_rename = (folder, items, {row['_name'] for row in names}, tab.name_max)
        return True

    @Slot()
    def dismissBatchRename(self):
        self._batch_rename = None

    def batch_rename_plan(self, search, replacement, numbered, first_number):
        if self._batch_rename is None or (not numbered and not search):
            return [], '', 0
        _, items, names, name_max = self._batch_rename
        if numbered and not 1 <= first_number <= 999999:
            return [], 'Enter a starting number from 1 to 999999.', len(items)
        digits = max(2, len(str(first_number + len(items) - 1)))
        proposed = set()
        plan = []
        for index, item in enumerate(items):
            source = Path(item['source'])
            if numbered:
                prefix = f'{first_number + index:0{digits}d} - '
                # Keep hidden entries hidden and preserve the original name bytes.
                name = '.' + prefix + source.name[1:] if source.name.startswith('.') else prefix + source.name
            else:
                name = source.name.replace(search, replacement)
            if name == source.name:
                continue
            if not valid_entry_name(name) or (name_max >= 0 and len(os.fsencode(name)) > name_max):
                return [], f'Invalid new name for {display(source.name)}.', len(items)
            if name in names or name in proposed:
                return [], f'{display(name)} would conflict with another item.', len(items)
            proposed.add(name)
            plan.append(dict(item, destination=str(source.with_name(name))))
        return plan, '' if plan else 'No names would change.', len(items)-len(plan)

    @Slot(str, str, bool, int, result='QVariantMap')
    def batchRenamePreview(self, search, replacement, numbered, first_number):
        items, error, unchanged = self.batch_rename_plan(search, replacement, numbered, first_number)
        return dict(items=[dict(before=display(Path(item['source']).name),
                                after=display(Path(item['destination']).name)) for item in items],
                    error=error, unchanged=unchanged)

    @Slot(str, str, bool, int)
    def submitBatchRename(self, search, replacement, numbered, first_number):
        if self.closing or self._batch_rename is None:
            return
        items, _, _ = self.batch_rename_plan(search, replacement, numbered, first_number)
        if items:
            self.enqueue('rename', items, batch_rename_folder=self._batch_rename[0])

    @Slot()
    def cutFiles(self):
        self.publishFiles('move')

    @Slot(bool, bool)
    def copyLocations(self, folder, urls):
        if self.closing or not self.clipboard or self.browser.busy:
            return
        tab = self.browser.current
        paths = [tab.path] if folder else [row['_path'] for row in tab.rows if row['_name'] in tab.selection]
        if not paths:
            return
        try:
            self.clipboard.publish_locations(paths, urls)
        except ValueError as error:
            self._message = str(error)
        else:
            count = len(paths)
            label = 'URL' if urls else 'path'
            suffix = 's' if count > 1 else ''
            self._message = f'Copied {count} {label}{suffix}.'
        self.changed.emit()

    def publishFiles(self, operation):
        if self.closing or not self.clipboard:
            return
        identity = self.begin_operation('clipboard_cut' if operation == 'move' else 'clipboard_copy')
        if operation == 'move' and (self.browser.busy or not self.browser.canCreateFolder):
            self.finish_operation(identity, 'not_writable')
            self._message = 'Open a writable folder before cutting.'
            self.changed.emit()
            return
        items = self.selected_items()
        if not items:
            self.finish_operation(identity, 'invalid_selection')
            return
        try:
            self.clipboard.publish_files(items, operation)
        except ValueError as error:
            self.finish_operation(identity, 'clipboard_error')
            self._message = str(error)
        else:
            self.finish_operation(identity, 'completed')
            action = 'Cut' if operation == 'move' else 'Copied'
            self._message = f'{action} 1 item.' if len(items) == 1 else f'{action} {len(items)} items.'
        self.changed.emit()

    @Slot()
    def pasteFiles(self):
        self.transfer_into_folder(-1)

    @Slot()
    def moveFilesHere(self):
        self.transfer_into_folder(-1, move_here=True)

    @Slot(int, int)
    def pasteIntoFolder(self, index, generation):
        if index >= 0 and self.browser.generation == generation and self.browser.selectedRows == [index]:
            self.transfer_into_folder(index)

    @Property(int, constant=True)
    def dragDistance(self):
        return QGuiApplication.styleHints().startDragDistance()

    @Slot(result=bool)
    def moveModifierHeld(self):
        return QGuiApplication.keyboardModifiers() == Qt.KeyboardModifier.ShiftModifier

    @Slot(QObject, bool, result='QVariantMap')
    def beginFileDrag(self, origin, moving):
        tab = self.browser.current
        if self.closing or tab.loading or not tab.directory_identity or not self.clipboard or origin is None:
            return {}
        items = self.selected_items()
        if not items:
            return {}
        try:
            offer = {}
            if len(items) <= 64:
                offer['application/x-luma-file-drag-identities+json'] = desktop_binding(items).decode('ascii')
            offer['text/uri-list'] = self.clipboard.begin_drag(
                self, origin, tab.directory_identity, items, 'move' if moving else 'copy')
            return offer
        except ValueError as error:
            self._message = str(error)
            self.changed.emit()
            return {}

    @Slot()
    def endFileDrag(self):
        if self.clipboard:
            self.clipboard.end_drag(self)

    def tab_for_drop(self, kind, index):
        return self.browser.tab_by_id(index) if kind == 'tab' else self.browser.current

    def drop_target(self, area, tab, kind, index):
        if self.closing or not self.clipboard or tab is None:
            return None
        source = self.clipboard.drag_offer
        if kind in ('place', 'breadcrumb', 'favorite'):
            if kind == 'favorite':
                directory = self.browser.favorite_drop_target(area, index)
            elif kind == 'place':
                directory = self.browser.place_by_index(index)
            else:
                directory = self.browser.breadcrumb_target(tab, index)
            if not directory or not (identity := directory.get('_directory_identity')):
                return None
            if source and (any(item['source'] == directory['path'] for item in source.items)
                           or (source.owner is self and identity == source.directory_identity)):
                return None
            target = dict(path=directory['path'], identity=identity, location_drop=True)
            if link := directory.get('_link_identity'):
                target['link_identity'] = link
            return target
        if tab.loading or not tab.directory_identity:
            return None
        if kind == 'tab':
            index = -1
        elif kind != 'row' or not -1 <= index < len(tab.rows):
            return None
        row = tab.rows[index] if index >= 0 else None
        if row and row['link'] and row['unavailable']:
            return None
        if row and row['directory']:
            if source and any(item['source'] == row['_path'] for item in source.items):
                return None
            return self.browser.folder_row_target(tab, index)
        if tab.read_only or (source is not None and source.owner is self
                             and tab.directory_identity == source.directory_identity):
            return None
        target = dict(path=tab.path, identity=tab.directory_identity)
        if kind == 'tab':
            target['tab_drop'] = True
        return target

    @Slot(QObject, str, int, QObject, result=str)
    def hoverFileDrop(self, area, kind, index, origin):
        tab = self.tab_for_drop(kind, index)
        target = self.drop_target(area, tab, kind, index)
        self.clearFileDrop(area)
        if target is None:
            return ''
        source = self.clipboard.drag_offer
        mode = source.operation if source is not None else 'copy'
        if mode == 'move' and source.origin is not origin:
            return ''
        self._drop_hover = (area, tab, target, source)
        return mode

    @Slot(QObject)
    def clearFileDrop(self, area):
        if self._drop_hover is not None and self._drop_hover[0] is area:
            self._drop_hover = None

    def drop_target_matches(self, hover, kind, index):
        area, tab, target, _ = hover
        current = self.tab_for_drop(kind, index)
        if tab is not current or self.closing or not self.clipboard:
            return False
        if tab.loading and kind == 'row' and target.get('folder_row'):
            # A rescan keeps the last rendered rows. Only reuse an existing
            # binding. The queue checks the live folder and link identities.
            return self.browser.folder_row_target(tab, index, during_refresh=True) == target
        return self.drop_target(area, current, kind, index) == target

    @Slot(QObject, str, int, result=bool)
    def fileDropTargetCurrent(self, area, kind, index):
        hover = self._drop_hover
        return (hover is not None and hover[0] is area and self.drop_target_matches(hover, kind, index)
                and self.clipboard.drag_offer is hover[3])

    @Slot(QObject, str, int, QObject, QByteArray, bool, QByteArray, result=bool)
    def dropFiles(self, area, kind, index, origin, payload, desktop_copy, binding):
        hover = self._drop_hover
        if hover is None or hover[0] is not area:
            return False
        self._drop_hover = None
        _, tab, target, source = hover
        payload = bytes(payload)
        try:
            if not self.drop_target_matches(hover, kind, index):
                raise ValueError('The drop destination changed.')
            if self.clipboard.drag_offer is not source:
                raise ValueError('The file drag changed.')
            operation = source.operation if source is not None else 'copy'
            if operation == 'move' and (source.origin is not origin or source.payload != payload):
                raise ValueError('The move must come from the original Files drag.')
            items = self.clipboard.drop_items(payload)
            if desktop_copy:
                items = bind_desktop_item(bytes(binding), operation, items, source='drop')
        except ValueError as error:
            self._message = str(error)
            self.changed.emit()
            return False
        view_path = tab.path

        def admitted(accepted):
            if accepted or self.closing or tab.path != view_path or tab.loading:
                return
            # The destination can change outside the running directory watcher.
            if tab is self.browser.current:
                self.browser.refresh()
            elif kind == 'tab' and tab.directory_identity is target['identity']:
                tab.directory_identity = None

        self.enqueue(operation, items, on_admitted=admitted, clipboard_destination=target)
        return True

    def paste_target(self, tab, index):
        if index >= 0:
            return self.browser.folder_row_target(tab, index)
        if not tab.loading and tab.directory_identity and not tab.read_only:
            return dict(path=tab.path, identity=tab.directory_identity)
        return None

    def transfer_into_folder(self, index, *, move_here=False):
        if self.closing or not self.clipboard:
            return False
        tab = self.browser.current
        view_path = tab.path
        generation = self.browser.generation
        folder = self.paste_target(tab, index)
        if folder is None:
            self.reject_operation('paste', 'not_writable')
            self._message = 'Open a writable folder before pasting.'
            self.changed.emit()
            return False
        try:
            operation, items, offer = self.clipboard.read()
            if (self.closing or tab is not self.browser.current or self.paste_target(tab, index) != folder
                    or (index >= 0 and (self.browser.generation != generation
                                       or self.browser.selectedRows != [index]))):
                raise ValueError('The paste destination changed.')
            pending_cut = None
            if move_here or operation == 'move':
                pending_cut = self.clipboard.reserve_move(offer, items, operation)
                operation = 'move'
        except ValueError as error:
            self.reject_operation('paste', 'paste_unavailable')
            self._message = str(error)
            self.changed.emit()
            return False
        def admitted(accepted):
            if pending_cut is not None:
                self.clipboard.finish_move_admission(pending_cut, accepted)
            if (index >= 0 and not accepted and not self.closing and tab is self.browser.current
                    and tab.path == view_path and not tab.loading):
                self.browser.refresh()

        if index >= 0:
            folder['paste'] = True
        self.enqueue(operation, items, on_admitted=admitted, clipboard_destination=folder,
                     select_paste=index < 0 and len(items) == 1)
        return True

    @Slot(str)
    def submit(self,destination):
        if not self._draft or self.closing:return
        if self._draft['operation'] == 'mkdir':
            if not valid_entry_name(destination):
                self._message = 'Enter a folder name without a slash.'
                self.changed.emit()
                return
            item = dict(name=destination, folder=self._draft['folder'], folder_identity=self._draft['folder_identity'])
            self._draft = {}
            self.enqueue('mkdir', [item])
            return
        operation=self._draft['operation'];items=[dict(i)for i in self._draft['items']]
        if operation=='rename':
            if not valid_entry_name(destination):
                self._message='Enter a file name without a slash.';self.changed.emit();return
            source = Path(items[0]['source'])
            if destination == source.name:
                return
            items[0]['destination'] = str(source.with_name(destination))
        elif operation!='trash':
            suggested = self._draft.get('suggested_destination')
            if suggested is not None and destination == display(suggested):
                destination = suggested
            if not os.path.isabs(destination)or '\x00' in destination:
                self._message='Enter an absolute destination '+('folder.'if len(items)>1 else 'path including the file name.');self.changed.emit();return
            for item in items:
                item['destination']=str(Path(destination)/Path(item['source']).name) if len(items)>1 else destination
        self._draft={}
        self.enqueue(operation,items)

    def enqueue(self, operation, items, *, on_admitted=None, select_paste=False, **options):
        request=dict(operation='enqueue_batch',file_operation=operation,items=items,**options)
        self.admit_batch(request, on_admitted, select_paste=select_paste)

    def admit_batch(self, request, on_admitted, *, select_paste=False):
        batch_id = str(uuid.uuid4())
        self.begin_operation(request.get('file_operation', request['operation']), batch_id)
        request['id'] = batch_id
        request['schedule'] = True
        self._pending.append(batch_id)
        if request.get('file_operation') == 'rename' and 'batch_rename_folder' not in request:
            item = request['items'][0]
            source = Path(item['source'])
            tab = self.browser.current
            if str(source.parent) == tab.path and tab.selection == {source.name}:
                self._result_selection = batch_id, self.browser.result_selection_context(), item['source_identity']
        elif (request.get('file_operation') == 'restore_trash' and len(request['items']) == 1
              and 'restore_folder' not in request):
            item = request['items'][0]
            if item.get('original') and str(Path(item['original']).parent) == self.browser.current.path:
                self._result_selection = batch_id, self.browser.result_selection_context(), item['identity']
        elif select_paste:
            identity = request['items'][0].get('source_identity')
            if request['file_operation'] == 'copy':
                # A copy has a new inode. Follow only the worker's actual output,
                # and only if the original view and selection are still current.
                self._result_selection = batch_id, self.browser.result_selection_context(), None
            elif identity:
                self._result_selection = batch_id, self.browser.result_selection_context(), identity
        def admitted(events):
            batch = next((e['batch'] for e in events if e.get('event') == 'batch_accepted'
                          and e['batch']['id'] == batch_id), None)
            accepted = batch is not None
            if accepted:self._accepted[batch_id] = batch['dispatch_order']
            else:
                self.finish_operation(batch_id, 'admission_failed')
                if batch_id in self._pending:self._pending.remove(batch_id)
                if not any(event.get('event') == 'error' for event in events):
                    self.sidecar(dict(operation='abandon_dispatch', target_id=batch_id))
            if on_admitted is not None:on_admitted(accepted)
            if accepted and (self.closing or batch_id in self._cancel_after_accept):self.cancelBatch(batch_id)
            self._pump()
        self.sidecar(request,admitted)

    @Slot(str)
    def retryFailedItem(self, item_id):
        if (self.busy or self.closing or not any(item['id'] == item_id and item['can_retry']
                                               for item in self._batch_details.get('items', []))):
            return
        batch_id = self._batch_details['id']
        page = self._batch_details['page']
        review_only = self._batch_details['review_only']
        path_query = self._batch_details['path_query']

        def admitted(accepted):
            if self.closing or self._batch_details.get('id') != batch_id:
                return
            if accepted:
                self.dismissBatch()
            else:
                self.request_batch_page(batch_id, page, review_only=review_only, path_query=path_query)

        self.admit_batch(dict(operation='retry_batch_item', target_id=item_id), admitted)

    def _pump(self):
        if self._result_selection is not None and self._result_selection[0] not in self._pending:
            self._result_selection = None
        if self.closing or self.process is not None:return
        # Admission workers may finish in a different order than they committed.
        if self._pending and all(batch_id in self._accepted for batch_id in self._pending):
            self._running_batch = min(self._pending, key=self._accepted.__getitem__)
            self.launch(dict(operation='run_batch',target_id=self._running_batch,sample_progress=True))

    @Slot(str)
    def cancelBatch(self,batch_id):
        if batch_id==self._running_batch and self.process is not None:
            self.cancel();return
        if batch_id in self._pending:self._pending.remove(batch_id)
        if batch_id not in self._accepted and not any(row['id'] == batch_id for row in self.queue_rows()):
            self._cancel_after_accept.add(batch_id);return
        self._accepted.pop(batch_id, None)
        self._cancel_after_accept.discard(batch_id)
        def cancelled(events):
            state = next((e['batch']['state'] for e in events
                          if e.get('event') == 'batch' and e['batch']['id'] == batch_id), None)
            self.finish_batch(batch_id, state, 0)
            self._pump()
        self.sidecar(dict(operation='cancel_batch',target_id=batch_id),cancelled)

    @Slot(str)
    def resumeBatch(self,batch_id):
        if not self.busy and not self.closing:
            self.launch(dict(operation='resume_batch', target_id=batch_id, schedule=True))

    @Slot()
    def reloadQueue(self):
        self.dismissQueue()
        self.showQueuePage(0)

    @Slot()
    def dismissQueue(self):
        self._queue_view = None
        self._queue_request = None
        self.dismissBatch()

    @Slot(int)
    def showQueuePage(self, page):
        if self.closing or self._queue_request is not None or page < 0:
            return
        request = str(uuid.uuid4())
        self._queue_request = request
        previous = self._batches

        def returned(events):
            if self._queue_request != request:
                return
            self._queue_request = None
            snapshot = next((event for event in events if event.get('event') == 'queue_page'), None)
            if snapshot is not None:
                self._queue_view = snapshot
                if snapshot['page'] == 0 and self._batches is previous:
                    self._batches = snapshot['batches']

        self.sidecar(dict(operation='queue_history_page', id=request, page=page), returned)

    def sidecar(self,request,callback=None):
        process=QProcess(self);self._sidecars[process]=request['operation'];buffer=bytearray();events=[]
        request=dict(dict(id=str(uuid.uuid4()),parent_pid=os.getpid()),**request)
        def read():
            buffer.extend(bytes(process.readAllStandardOutput()))
            while b'\n'in buffer:
                line,_,rest=buffer.partition(b'\n');buffer[:]=rest
                try:event=json.loads(line)
                except ValueError:continue
                events.append(event);self.handle_event(event)
            if len(buffer)>8*1024*1024:
                self._message='The queue reply exceeded its limit.';process.terminate();buffer.clear()
            self.changed.emit()
        def done(code,status):
            if process not in self._sidecars:return
            read();self._sidecars.pop(process,None)
            if code:self._message='The queue worker stopped. Check Queue before retrying.'
            if callback:callback(events)
            process.deleteLater()
            self.flush_journal()
            self.changed.emit();self.settled.emit();self._pump()
        def failed(error):
            if error==QProcess.FailedToStart:done(1,None)
        process.readyReadStandardOutput.connect(read);process.finished.connect(done);process.errorOccurred.connect(failed)
        process.started.connect(lambda:process.write(json.dumps(request,ensure_ascii=True).encode()+b'\n'))
        process.start(sys.executable,[str(Path(__file__).with_name('task_worker.py'))]);self.changed.emit()

    def handle_event(self,event):
        kind=event.get('event')
        if kind=='task':self._task=event['task'];self._message=self._task.get('message','')
        elif kind=='history':
            self._history=event['tasks']
            self._history_pages = event.get('pages', 1)
            if self._history_view is not None:
                if self._history_view['page'] >= self._history_pages:
                    self._history_view = None
                else:
                    # A recovered or undone older receipt can move into the latest page.
                    latest = {task['id']: task for task in self._history}
                    self._history_view['tasks'] = [latest.get(task['id'], task)
                                                   for task in self._history_view['tasks']]
            if not self._message and any(t['state']=='needs_attention' for t in self._history):
                self._message='Some tasks need attention. Open History to inspect their recorded locations.'
        elif (kind == 'history_page' and self._history_page_request is not None
              and event['request_id'] == self._history_page_request):
            self._history_pages = event['pages']
            if event['page'] == 0:
                self._history = event['tasks']
                self._history_view = None
            else:
                self._history_view = event
            self._history_page_request = None
        elif kind=='recovery_plan':self._recovery=event['plan']
        elif kind=='error':self._message=QGuiApplication.translate('Files', event['message'])
        elif kind=='batches':self._batches=event['batches']
        elif kind=='batch_details' and self._details_request is not None and event.get('request_id') == self._details_request:
            batch = event['batch']
            self._result_targets = {}
            items = []
            for item in batch['items']:
                row = dict(item)
                if result := row.pop('result', None):
                    self._result_targets[row['id']] = result
                row['can_show_result'] = result is not None
                for key in ('source', 'destination', 'message'):
                    row[key] = display(row[key])
                items.append(row)
            self._batch_details = dict(batch, items=items)
        elif kind in ('batch','batch_accepted','batch_resumed'):
            value=event['batch'];self._batches=[value]+[b for b in self._batches if b['id']!=value['id']]
            if kind == 'batch' and self._request_operation in ('undo_batch', 'redo_latest'):
                self._message = value.get('message', '')
                for action in ('Undid', 'Redid'):
                    count = value['counts'].get('undone' if action == 'Undid' else 'completed', 0)
                    if self._message == f'{action} {count} items.':
                        self._message = QGuiApplication.translate('Files', action + ' {count} items.').format(count=count)
            if kind=='batch' and value['state'] in ('partial','failed','needs_attention') and not self._message:
                self._message=BATCH_REVIEW_MESSAGE
            if kind=='batch_resumed':
                self._accepted[value['id']] = value['dispatch_order']
                if self.closing:self.cancelBatch(value['id'])
                elif value['id']not in self._pending:self._pending.append(value['id'])

    def apply_journal(self, journal):
        stamp, history, batches = journal
        if stamp <= self._journal_ns:
            return
        self._journal_ns = stamp
        self.handle_event(history)
        self.handle_event(batches)
        if self._queue_view is not None:
            # Keep the browsed rows stable during mutations. A deliberate page
            # change reads the current ordering and clamps an obsolete page.
            pages = batches.get('pages', self._queue_view['pages'])
            self._queue_view['pages'] = max(pages, self._queue_view['page'] + 1)

    def receive_journal(self, journal):
        if self.closing or journal[0] <= self._journal_ns:
            return
        if self._deferred_journal is None or journal[0] > self._deferred_journal[0]:
            self._deferred_journal = journal
        if not self.busy:
            self.flush_journal()
            self.changed.emit()

    def flush_journal(self):
        # Do not replace this window's in-flight queue state with a peer's snapshot.
        if not self.busy and self._deferred_journal is not None:
            journal, self._deferred_journal = self._deferred_journal, None
            self.apply_journal(journal)

    @Slot(str)
    def reviewRecovery(self,task_id):
        if not self.busy and not self.closing:
            self._recovery={};self.launch(dict(operation='inspect_recovery',target_id=task_id))

    @Slot()
    def dismissRecovery(self):
        self._recovery={};self.changed.emit()

    @Slot()
    def applyRecovery(self):
        if not self.busy and not self.closing and self._recovery.get('can_apply'):
            request=dict(operation='recover',target_id=self._recovery['target_id'],receipt=self._recovery['receipt'])
            self._recovery={};self.launch(request)

    @Slot()
    def reloadHistory(self):
        self.dismissHistory()
        if not self.busy and not self.closing:
            self.launch(dict(operation='history'))

    @Slot()
    def dismissHistory(self):
        self._history_view = None
        self._history_page_request = None
        self.changed.emit()

    @Slot(int)
    def showHistoryPage(self, page):
        if not self.busy and not self.closing and 0 <= page < self._history_pages:
            if page == 0:
                self.reloadHistory()
            else:
                self._history_page_request = str(uuid.uuid4())
                self.launch(dict(operation='history_page', id=self._history_page_request, page=page))

    @Slot()
    def undoLatest(self):
        if task_id := self._undo_target():
            task = next(t for t in self._history if t['id'] == task_id)
            count = self._undo_count(task)
            if count > 1:
                self.launch(dict(operation='undo_batch', target_id=task['batch_id'], latest_id=task_id, count=count))
            else:
                self.launch(dict(operation='undo_latest', target_id=task_id))

    @Slot()
    def redoLatest(self):
        if task := self._redo_target():
            self.launch(dict(operation='redo_latest', target_id=task['id'], redo_token=task['redo_token']))

    @Slot(str)
    def undo(self,task_id):
        if not self.busy and not self.closing:self.launch(dict(operation='undo',target_id=task_id))

    @Property(str, notify=changed)
    def undoingBatch(self):
        return self._request_target if self.process is not None and self._request_operation == 'undo_batch' else ''

    @Slot(str)
    def undoBatch(self, batch_id):
        if (not self.busy and not self.closing
                and any(row['id'] == batch_id and row.get('can_undo_completed') for row in self.queue_rows())):
            self.launch(dict(operation='undo_batch', target_id=batch_id))

    @Slot(str, bool)
    def choose(self, choice, apply_remaining):
        if choice == 'merge' and (not self.conflictCanMerge or apply_remaining):
            return
        if self.conflict and (choice != 'replace' or self.conflictCanReplace):
            self.clear_operation_result()
            self._decision_revision = self.browser.navigationRevision
            self._decision = dict(id=self._request_target, operation=self._task['operation'])
            if self._operation and self._operation['id'] == self._request_target:
                self._operation = None
            self.send(dict(command='choice', choice=choice, item_id=self._task['id'],
                           apply_remaining=apply_remaining and self.conflictCanApplyRemaining))
            # Hide the prompt while the worker applies the original answer.
            self._task=dict(self._task,state='resolving_conflict');self.changed.emit()

    @Slot()
    def cancel(self):
        if self.process and self._request_operation in ('run_batch','undo_batch'):self.send(dict(command='cancel'))
        elif self._pending:self.cancelBatch(self._pending[0])
        elif self.process:self.send(dict(command='cancel'))

    def shutdown(self):
        self.previewConflict(False)
        self.closing=True;self.cancel()
        self.cancel_result_lookup()
        self.discardRestoreTrashTo()
        self.endFileDrag()
        for batch_id in list(self._pending):
            if batch_id!=self._running_batch:self.cancelBatch(batch_id)

    def send(self,value):
        if self.process and self.process.state()==QProcess.Running:self.process.write(json.dumps(value,ensure_ascii=True).encode()+b'\n')

    def launch(self,request):
        if self.process is not None or self.closing:return
        process=QProcess(self);self.process=process;self._request_operation=request['operation']
        self._request_target = request.get('target_id', '')
        result_selection = None
        history_action = self._request_operation in ('undo_latest', 'redo_latest')
        if history_action:
            history_context = self.browser.result_selection_context()
        if (self._request_operation == 'run_batch' and self._result_selection is not None
                and self._result_selection[0] == self._request_target):
            result_selection, self._result_selection = self._result_selection, None
        if self._request_operation not in READ_ONLY_TASK_REQUESTS:
            self._message = ''
            self._feedback_batch_id = self._request_target if self._request_operation == 'run_batch' else ''
            operation=next((b['operation']for b in self._batches if b['id']==request.get('target_id')),request['operation'])
            self._task=dict(operation=operation,state='preparing')
        request=dict(dict(id=str(uuid.uuid4()),parent_pid=os.getpid()),**request)
        buffer=bytearray();errors=bytearray();received=False
        journal_events = {}
        batch_state = None
        def read():
            nonlocal received, batch_state
            buffer.extend(bytes(process.readAllStandardOutput()))
            while b'\n' in buffer:
                line,_,rest=buffer.partition(b'\n');buffer[:]=rest
                try:event=json.loads(line)
                except ValueError:
                    self._message='The file worker returned an invalid reply.';continue
                received=True
                if event['event'] == 'batch' and event['batch']['id'] == request.get('target_id'):
                    batch_state = event['batch']['state']
                if event.get('journal_ns') and event['event'] in ('history', 'batches'):
                    journal_events[event['event']] = event
                else:
                    self.handle_event(event)
            if len(buffer)>8*1024*1024:
                self._message='The file worker reply exceeded its limit.';self.cancel();buffer.clear()
            self.changed.emit()
        def stderr():
            errors.extend(bytes(process.readAllStandardError()));del errors[:-8192]
        def finished(code,status):
            if self.process is not process:return
            read();stderr();self.process=None
            if request['operation']=='run_batch':
                batch_id=request['target_id']
                self.finish_batch(batch_id, batch_state, code)
                if batch_id in self._pending:self._pending.remove(batch_id)
                self._accepted.pop(batch_id, None)
                self._running_batch=None
                if code:
                    self.sidecar(dict(operation='abandon_dispatch', target_id=batch_id))
            if code or not received:
                self._message='The file worker stopped. Check task history before trying again.'
                if request['operation'] == 'resume_batch':
                    self.sidecar(dict(operation='abandon_dispatch', target_id=request['target_id']))
            if errors:self._message='The file worker reported an error. Check task history.'
            process.deleteLater()
            history = journal_events.get('history')
            batches = journal_events.get('batches')
            if not code and history and batches and history['journal_ns'] == batches['journal_ns']:
                journal = (history['journal_ns'], history, batches)
                self.apply_journal(journal)
                self.journalUpdated.emit(journal)
            elif history and history['journal_ns'] > self._journal_ns:
                # Recovery can still use receipts if reading the batch database failed.
                self._journal_ns = history['journal_ns']
                self.handle_event(history)
            self.flush_journal()
            if not self.closing and request['operation'] not in READ_ONLY_TASK_REQUESTS:
                if (history_action and not code and not errors and self._task.get('id') == request['target_id']
                        and self._task.get('state') == ('completed' if request['operation'] == 'redo_latest' else 'undone')):
                    self._history_result(history_context, request['operation'] == 'redo_latest')
                if result_selection is not None and not code and self._task.get('state') == 'completed':
                    _, context, source_identity = result_selection
                    result = self._task.get('output_identity')
                    if result and source_identity is None and self._task.get('operation') == 'copy':
                        self._pasted_item = self._task['id']
                        self.browser.follow_task_entry(context, Path(self._task['destination']).name, result)
                    elif result and source_identity and all(result[key] == source_identity[key] for key in ('dev', 'ino')):
                        self.browser.follow_task_entry(context, Path(self._task['destination']).name, result)
                self.browser.refresh()
            self.changed.emit();self.settled.emit()
            if not self.closing:
                if code and request['operation']!='history':self.launch(dict(operation='history'))
                else:QTimer.singleShot(0,self._pump)
        def failed(error):
            if error==QProcess.FailedToStart:
                self._message='Could not start the file worker. Queued items remain available in Queue.'
                self.process=None
                if request['operation']=='run_batch':
                    batch_id = request['target_id']
                    self.finish_operation(batch_id, 'worker_error')
                    if batch_id in self._pending:self._pending.remove(batch_id)
                    self._accepted.pop(batch_id, None)
                    self._running_batch=None
                    self.sidecar(dict(operation='abandon_dispatch', target_id=batch_id))
                process.deleteLater()
                self.flush_journal()
                self.changed.emit();self.settled.emit()
                if not self.closing:QTimer.singleShot(0,self._pump)
        process.readyReadStandardOutput.connect(read)
        process.readyReadStandardError.connect(stderr)
        def started():
            self.send(request)
            if self.closing:self.cancel()
        process.started.connect(started)
        process.finished.connect(finished);process.errorOccurred.connect(failed)
        process.start(sys.executable,[str(Path(__file__).with_name('task_worker.py'))])
        self.changed.emit()
