"""Qt state for isolated file workers; filesystem work stays in task_worker.py."""
import json
import os
from pathlib import Path
import sys
import uuid

from PySide6.QtCore import QObject, Property, QProcess, QTimer, Signal, Slot
from scan import display


class FileTasks(QObject):
    changed=Signal()
    settled=Signal()

    def __init__(self,browser):
        super().__init__(browser)
        self.browser=browser
        self.process=None
        self._task={};self._history=[];self._draft={};self._message='';self.closing=False
        self._recovery={};self._request_operation=''
        QTimer.singleShot(0,lambda:self.launch(dict(operation='history')))

    @Property(bool,notify=changed)
    def busy(self):return self.process is not None

    @Property(bool,notify=changed)
    def mutating(self):return self.busy and self._request_operation not in ('history','inspect_recovery')

    @Property('QVariantMap',notify=changed)
    def recoveryPlan(self):
        return dict(target_id=self._recovery.get('target_id',''),can_apply=self._recovery.get('can_apply',False),
                    message=display(self._recovery.get('message','')),
                    actions=[display(a['label']) for a in self._recovery.get('actions',[])])

    @Property(str,notify=changed)
    def message(self):return display(self._message)

    @Property(str,notify=changed)
    def state(self):return self._task.get('state','')

    @Property(str,notify=changed)
    def progress(self):
        task=self._task
        if not task:return ''
        total=task.get('bytes_total',0)
        count=f" · {task.get('bytes_done',0)} / {total} bytes" if total else ''
        return task.get('operation','').title()+' · '+task.get('state','')+count

    @Property(float,notify=changed)
    def fraction(self):return min(1,self._task.get('bytes_done',0)/max(1,self._task.get('bytes_total',0)))

    @Property(bool,notify=changed)
    def indeterminate(self):return not self._task.get('bytes_total',0)

    @Property(bool,notify=changed)
    def conflict(self):return self.busy and self.state=='waiting_conflict'

    @Property(str,notify=changed)
    def conflictName(self):return display(self._task.get('conflict',{}).get('name',''))

    @Property(bool,notify=changed)
    def canUndo(self):return not self.busy and any(t.get('undo_available') and t['state']=='completed' for t in self._history)

    @Property('QVariantList',notify=changed)
    def history(self):
        return [dict(id=t['id'],operation=t['operation'],state=t['state'],source=display(t.get('source') or ''),
                     destination=display(t.get('destination') or ''),undo=t.get('undo_available',False),message=display(t.get('message','')),can_recover=t['state']=='needs_attention',
                     recovery=('\n'.join(display(step['source'])+' → '+display(step['destination']) for step in t.get('mutations',[])+t.get('recovery_mutations',[])) + ('\nStaging: '+display(t['stage']) if t.get('stage') and not t.get('stage_removed') else '')) if t['state']=='needs_attention' else '')
                for t in self._history]

    @Property(str,notify=changed)
    def draftName(self):return display(Path(self._draft.get('source','')).name)

    @Property(str,notify=changed)
    def suggestion(self):
        source=self._draft.get('source','')
        if self._draft.get('operation')=='rename':return display(Path(source).name)
        path=Path(source)
        return display(str(path.with_name(path.stem+' copy'+path.suffix))) if source else ''

    @Slot(str,result=bool)
    def prepare(self,operation):
        if self.busy or self.closing:return False
        row=self.browser.current.selected_row
        if not 0<=row<len(self.browser.current.rows):return False
        selected=self.browser.current.rows[row]
        if not selected.get('_identity'):
            self._message='Refresh this folder and select the item again.';self.changed.emit();return False
        self._draft=dict(operation=operation,source=selected['_path'],source_identity=selected['_identity'])
        self._message='';self.changed.emit();return True

    @Slot(str)
    def submit(self,destination):
        if not self._draft or self.busy or self.closing:return
        request=dict(self._draft)
        if request['operation']=='rename':
            if not destination or destination in ('.','..') or '/' in destination or '\x00' in destination:
                self._message='Enter a file name without a slash.';self.changed.emit();return
            request['destination']=str(Path(request['source']).with_name(destination))
        elif request['operation']!='trash':
            if not os.path.isabs(destination) or '\x00' in destination:
                self._message='Enter an absolute destination path including the file name.';self.changed.emit();return
            request['destination']=destination
        self._draft={};self.launch(request)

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
        if not self.busy and not self.closing:self.launch(dict(operation='history'))

    @Slot()
    def undoLatest(self):
        for task in self._history:
            if task.get('undo_available') and task['state']=='completed':self.undo(task['id']);return

    @Slot(str)
    def undo(self,task_id):
        if not self.busy and not self.closing:self.launch(dict(operation='undo',target_id=task_id))

    @Slot(str)
    def choose(self,choice):
        if self.conflict:
            self.send(dict(command='choice',choice=choice))
            # Hide the prompt while the worker applies the original answer.
            self._task=dict(self._task,state='resolving_conflict');self.changed.emit()

    @Slot()
    def cancel(self):
        if self.process:self.send(dict(command='cancel'))

    def shutdown(self):
        self.closing=True;self.cancel()

    def send(self,value):
        if self.process:self.process.write(json.dumps(value,ensure_ascii=True).encode()+b'\n')

    def launch(self,request):
        if self.busy or self.closing:return
        process=QProcess(self);self.process=process;self._message='';self._request_operation=request['operation']
        if request['operation'] not in ('history','inspect_recovery'):self._task=dict(operation=request['operation'],state='preparing')
        request=dict(dict(id=str(uuid.uuid4()),parent_pid=os.getpid()),**request)
        buffer=bytearray();errors=bytearray();received=False
        def read():
            nonlocal received
            buffer.extend(bytes(process.readAllStandardOutput()))
            while b'\n' in buffer:
                line,_,rest=buffer.partition(b'\n');buffer[:]=rest
                try:event=json.loads(line)
                except ValueError:
                    self._message='The file worker returned an invalid reply.';continue
                received=True
                if event.get('event')=='task':
                    self._task=event['task'];self._message=self._task.get('message','')
                elif event.get('event')=='history':
                    self._history=event['tasks']
                    if not self._message and any(t['state']=='needs_attention' for t in self._history):
                        self._message='Some tasks need attention. Open History to inspect their recorded locations.'
                elif event.get('event')=='recovery_plan':self._recovery=event['plan']
                elif event.get('event')=='error':self._message=event['message']
            if len(buffer)>8*1024*1024:
                self._message='The file worker reply exceeded its limit.';self.cancel();buffer.clear()
            self.changed.emit()
        def stderr():
            errors.extend(bytes(process.readAllStandardError()));del errors[:-8192]
        def finished(code,status):
            if self.process is not process:return
            read();stderr();self.process=None
            if code or not received:
                self._message='The file worker stopped. Check task history before trying again.'
            if errors:self._message='The file worker reported an error. Check task history.'
            process.deleteLater();self.changed.emit();self.settled.emit()
            if not self.closing:
                self.browser.refresh()
                if code and request['operation']!='history':QTimer.singleShot(0,lambda:self.launch(dict(operation='history')))
        def failed(error):
            if error==QProcess.FailedToStart:
                self._message='Could not start the file worker.'
                self.process=None;process.deleteLater();self.changed.emit();self.settled.emit()
        process.readyReadStandardOutput.connect(read)
        process.readyReadStandardError.connect(stderr)
        process.started.connect(lambda:self.send(request))
        process.finished.connect(finished);process.errorOccurred.connect(failed)
        process.start(sys.executable,[str(Path(__file__).with_name('task_worker.py'))])
        self.changed.emit()
