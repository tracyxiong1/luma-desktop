"""Submit trusted Dock drops to the Files task queue."""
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


class DockTrash(QObject):
    changed = Signal()

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop
        self.pending = None
        self.worker = None
        self.last = {}
        self._message = ''
        self.deadline = QTimer(self, singleShot=True, interval=5000)
        self.deadline.timeout.connect(self.cancel_pending)
        self.notice = QTimer(self, singleShot=True, interval=5000)
        self.notice.timeout.connect(lambda: self.publish(''))
        self.changed.connect(desktop.record_state)
        QCoreApplication.instance().aboutToQuit.connect(self.shutdown)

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
    def drop(self, payload, desktop_copy, binding):
        if self.busy or not self.desktop.ready:
            return False
        try:
            paths = parse_local_uri_list(bytes(payload), 'drop', max_bytes=12000, max_items=64)
            items = [dict(source=path) for path in paths]
            if desktop_copy:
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

    def reply(self, message):
        if self.pending is None or message.get('action_id') != self.pending[0]:
            return
        _, items = self.pending
        self.pending = None
        self.deadline.stop()
        if message.get('status') != 'accepted':
            self.fail(self.tr('The Trash drop expired. Drag the items again.'))
            return
        batch_id = str(uuid.uuid4())
        request = dict(id=batch_id, operation='dock_trash', parent_pid=os.getpid(), items=items)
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
            if code or status != QProcess.NormalExit or not batch:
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
            self.publish(message)
            self.notice.start()

        worker.readyReadStandardOutput.connect(read)
        worker.finished.connect(finished)
        worker.errorOccurred.connect(lambda failure: finished(1, QProcess.CrashExit)
                                     if failure == QProcess.FailedToStart else None)
        worker.started.connect(lambda: worker.write(json.dumps(request, ensure_ascii=True).encode()+b'\n'))
        worker.start()
        self.publish(self.tr('Moving to Trash…'))

    def shutdown(self):
        if self.worker:
            self.worker.terminate()
            self.worker.waitForFinished(1000)

    def snapshot(self):
        return dict(busy=self.busy, message=self.message, **self.last)
