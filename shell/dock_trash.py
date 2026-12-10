"""Submit trusted Dock drops to the Files task queue."""
from collections import deque
import json
import os
from pathlib import Path
import secrets
import sys
import uuid

from PySide6.QtCore import QByteArray, QCoreApplication, QObject, Property, QProcess, QTimer, Signal, Slot

from desktop_catalog import parse_local_uri_list
from file_clipboard_formats import bind_desktop_item


WORKER = Path(__file__).resolve().parents[1]/'files/task_worker.py'
MONITOR = WORKER.with_name('trash_monitor.py')


class DockTrash(QObject):
    changed = Signal()
    contentsChanged = Signal()

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop
        self.pending = None
        self.worker = None
        self.undo_requests = deque()
        self.stopping = False
        self.last = {}
        self._message = ''
        self._contents = 'unknown'
        self.deadline = QTimer(self, singleShot=True, interval=5000)
        self.deadline.timeout.connect(self.cancel_pending)
        self.notice = QTimer(self, singleShot=True, interval=5000)
        self.notice.timeout.connect(lambda: self.publish(''))
        self.changed.connect(desktop.record_state)
        self.contentsChanged.connect(desktop.record_state)
        desktop.notifications.trashUndo.connect(self.request_undo)
        QCoreApplication.instance().aboutToQuit.connect(self.shutdown)
        self.monitor = QProcess(self)
        self.monitor.setProgram(sys.executable)
        self.monitor.setArguments([str(MONITOR)])
        # Only stdout carries the observer's state. Avoid buffering stderr for
        # the lifetime of the session when filesystem watches keep failing.
        self.monitor.setStandardErrorFile(QProcess.nullDevice())
        self.monitor.readyReadStandardOutput.connect(self.read_contents)
        self.monitor.finished.connect(self.monitor_finished)
        self.monitor.errorOccurred.connect(self.monitor_error)
        self.monitor_retry = QTimer(self, singleShot=True, interval=2000)
        self.monitor_retry.timeout.connect(self.monitor.start)
        self.monitor_deadline = QTimer(self, singleShot=True, interval=15000)
        self.monitor_deadline.timeout.connect(lambda: self.set_contents('unknown'))
        self.monitor_retry.start(0)

    @Property(str, notify=contentsChanged)
    def contents(self):
        return self._contents

    def set_contents(self, state):
        if state != self._contents:
            self._contents = state
            self.contentsChanged.emit()

    def read_contents(self):
        while self.monitor.canReadLine():
            state = bytes(self.monitor.readLine()).rstrip()
            if state in (b'empty', b'full', b'unknown'):
                self.monitor_deadline.start()
                self.set_contents(state.decode('ascii'))

    def monitor_error(self, error):
        if error == QProcess.FailedToStart:
            self.monitor_finished()

    def monitor_finished(self, *_):
        self.monitor_deadline.stop()
        self.set_contents('unknown')
        if not self.stopping:
            self.monitor_retry.start(2000)

    @Property(str, notify=changed)
    def message(self):
        return self._message

    @Property(bool, notify=changed)
    def busy(self):
        return self.pending is not None or self.worker is not None

    def publish(self, message):
        self._message = message
        self.changed.emit()

    def fail(self, message):
        self.last = dict(state='failed', reason=message)
        self.publish(message)
        self.notice.start()

    @Slot(QByteArray, bool, QByteArray, result=bool)
    def drop(self, payload, has_binding, binding):
        if self.busy or not self.desktop.ready:
            return False
        try:
            paths = parse_local_uri_list(bytes(payload), 'drop', max_bytes=12000, max_items=64)
            items = [dict(source=path) for path in paths]
            if has_binding:
                items = bind_desktop_item(bytes(binding), 'copy', items, source='drop')
        except ValueError as error:
            self.fail(str(error))
            return False
        action = secrets.token_hex(16)
        self.pending = action, items
        self.last = dict(state='pending')
        self.notice.stop()
        self.deadline.start()
        self.desktop.command('dock_trash_accept', action_id=action)
        self.publish(self.tr('Checking dropped items…'))
        return True

    def cancel_pending(self):
        if self.pending is not None:
            self.pending = None
            self.deadline.stop()
            self.fail(self.tr('The Trash drop was interrupted. Drag the items again.'))
            self.start_undo()

    def reply(self, message):
        if self.pending is None or message.get('action_id') != self.pending[0]:
            return
        _, items = self.pending
        self.pending = None
        self.deadline.stop()
        if message.get('status') != 'accepted':
            self.fail(self.tr('The Trash drop expired. Drag the items again.'))
            self.start_undo()
            return
        batch_id = str(uuid.uuid4())
        request = dict(id=batch_id, operation='dock_trash', items=items)
        self.run(request, batch_id, self.drop_finished)
        self.publish(self.tr('Moving to Trash…'))

    def request_undo(self, batch_id):
        self.undo_requests.append(batch_id)
        self.start_undo()

    def start_undo(self):
        if self.busy or self.stopping or not self.undo_requests:
            return
        batch_id = self.undo_requests.popleft()
        request = dict(id=str(uuid.uuid4()), operation='undo_batch', target_id=batch_id)
        self.run(request, batch_id, self.undo_finished)
        self.publish(self.tr('Restoring items from Trash…'))

    def run(self, request, batch_id, done):
        request['parent_pid'] = os.getpid()
        self.worker = worker = QProcess(self)
        worker.setProgram(sys.executable)
        worker.setArguments([str(WORKER)])
        batch = None
        error = ''

        def read():
            nonlocal batch, error
            worker.setReadChannel(QProcess.StandardOutput)
            while worker.canReadLine():
                try:
                    event = json.loads(bytes(worker.readLine()))
                except ValueError:
                    continue
                if event.get('event') == 'batch' and event['batch']['id'] == batch_id:
                    batch = event['batch']
                elif event.get('event') == 'error':
                    error = event['message']

        def finished(code, status):
            if self.worker is not worker:
                return
            read()
            self.worker = None
            worker.deleteLater()
            if not self.stopping:
                done(batch if code == 0 and status == QProcess.NormalExit else None, batch_id, error)
                self.start_undo()

        worker.readyReadStandardOutput.connect(read)
        worker.finished.connect(finished)
        worker.errorOccurred.connect(lambda failure: finished(1, QProcess.CrashExit)
                                     if failure == QProcess.FailedToStart else None)
        worker.started.connect(lambda: worker.write(json.dumps(request, ensure_ascii=True).encode()+b'\n'))
        worker.start()

    def notify(self, title, body='', batch_id=None):
        self.desktop.notifications.send('dock_trash_notice', title=title, body=body, batch=batch_id,
                                        label=self.tr('Undo') if batch_id else None)

    def drop_finished(self, batch, batch_id, error):
        if not batch:
            self.fail(error or self.tr('The Trash task stopped. Check Files → Queue.'))
            return
        moved = batch['counts'].get('completed', 0)
        self.last = dict(state=batch['state'], batch=batch_id, moved=moved, total=batch['total'])
        if batch['state'] == 'completed':
            message = self.tr('Moved to Trash. Undo in Files → Queue.')
        elif moved:
            message = self.tr('Some items could not be moved. Check Files → Queue.')
        else:
            message = error or self.tr('Could not move the items. Check Files → Queue.')
        if batch['can_undo_completed']:
            title = self.tr('Item moved to Trash') if moved == 1 else self.tr('Items moved to Trash')
            body = message if batch['state'] != 'completed' else ''
            self.notify(title, body, batch_id)
        self.publish(message)
        self.notice.start()

    def undo_finished(self, batch, batch_id, _error):
        counts = batch['counts'] if batch else {}
        restored = bool(counts.get('undone') and not counts.get('completed') and not counts.get('needs_attention'))
        self.last = dict(state='undone' if restored else 'undo_incomplete', batch=batch_id)
        if restored:
            message = self.tr('Items restored from Trash')
            self.notify(message)
        else:
            message = self.tr('Could not finish undo. Check Files → Queue.')
            self.notify(self.tr('Trash undo incomplete'), message)
        self.publish(message)
        self.notice.start()

    def shutdown(self):
        self.stopping = True
        self.monitor_retry.stop()
        self.monitor_deadline.stop()
        if self.monitor.state() != QProcess.NotRunning:
            self.monitor.closeWriteChannel()
            if not self.monitor.waitForFinished(500):
                self.monitor.kill()
                self.monitor.waitForFinished(500)
        if self.worker:
            self.worker.terminate()
            self.worker.waitForFinished(1000)

    def snapshot(self):
        return dict(busy=self.busy, message=self.message, contents=self.contents, monitor_pid=self.monitor.processId(),
                    **self.last)
