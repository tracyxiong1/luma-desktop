"""Explicit default preference changes, isolated from Shell input and file I/O."""
import json
from pathlib import Path
import sys
from PySide6.QtCore import QObject,Property,QProcess,QTimer,Signal,Slot

ROOT=Path(__file__).resolve().parents[1]


class DefaultApplications(QObject):
    changed=Signal()
    def __init__(self,owner):
        super().__init__(owner);self.owner=owner;self.process=None;self.types=[];self.snapshot=None;self._message='';self.request='';self.output=bytearray();self.chosen=''
        self.timer=QTimer(self);self.timer.setSingleShot(True);self.timer.setInterval(15000);self.timer.timeout.connect(self.timeout)
        self.changed.connect(owner.publish)

    @Property(bool,notify=changed)
    def busy(self):return self.process is not None
    @Property(bool,notify=changed)
    def canSave(self):return bool(self.owner.ready and not self.owner.busy and self.snapshot is not None and self.types and not self.owner.target.get('default'))
    @Property(str,notify=changed)
    def fileTypes(self):return ', '.join(self.types)
    @Property(str,notify=changed)
    def message(self):return self._message

    def bind(self,result):
        self.types=result.get('mime_types',[]);self.snapshot=result.get('preference_snapshot');self._message=result.get('preference_error','');self.changed.emit()

    def reset(self):
        # A click already requested a persistent preference change. Closing the
        # file chooser does not turn it into a different write or an undo.
        self.request='';self.types=[];self.snapshot=None;self._message='';self.changed.emit()

    @Slot()
    def save(self):
        if not self.canSave:return
        self.request=self.owner.identity;self.chosen=self.owner.target['desktop_id'];self.saved_types=list(self.types)
        value=dict(content=self.owner.content.public(),desktop_id=self.chosen,
            entry_fingerprint=self.owner.target['entry_fingerprint'],mime_types=self.saved_types,snapshot=self.snapshot)
        data=(json.dumps(value,ensure_ascii=True)+'\n').encode()
        if len(data)>16384:self._message='This selection has too many file types. Choose fewer files.';self.changed.emit();return
        process=QProcess(self);self.process=process;self.output=bytearray()
        process.setProgram(sys.executable);process.setArguments([str(ROOT/'scripts/mime_preferences_worker.py')])
        process.readyReadStandardOutput.connect(lambda:self.read(process));process.readyReadStandardError.connect(lambda:process.readAllStandardError())
        process.finished.connect(lambda code,status:self.finished(process,code,status))
        process.errorOccurred.connect(lambda error:self.failed_start(process,error))
        process.started.connect(lambda:(process.write(data),process.closeWriteChannel()))
        process.started.connect(self.changed.emit)
        self._message='Saving default application…';self.timer.start();process.start();self.changed.emit()

    def read(self,process):
        if process is not self.process:process.readAllStandardOutput();return
        self.output.extend(bytes(process.readAllStandardOutput()))
        if len(self.output)>65536:process.kill()

    def failed_start(self,process,error):
        if error==QProcess.FailedToStart:self.finished(process,-1,QProcess.CrashExit)

    def timeout(self):
        if self.process:self.process.kill()

    def finished(self,process,code,status):
        if process is not self.process:return
        self.read(process);self.process=None;self.timer.stop()
        if self.request and self.request==self.owner.identity:
            try:
                result=json.loads(self.output)
                if code or status!=QProcess.NormalExit:raise ValueError('Saving could not be confirmed. Reopen to check the actual default.')
                if result.get('status')!='saved':raise ValueError(result.get('message','Could not save the default application.'))
                if result.get('desktop_id')!=self.chosen or result.get('mime_types')!=self.saved_types:raise ValueError('The preference reply does not match the original choice.')
                self.snapshot=result['snapshot']
                self.owner.rows=[dict(row,default=row['desktop_id']==self.chosen)for row in self.owner.rows]
                self._message='Default application saved.'
            except(ValueError,KeyError,TypeError)as error:self.snapshot=None;self._message=str(error)[:256]
        process.deleteLater();self.changed.emit()

    def state(self):return dict(busy=self.busy,types=self.types,message=self._message,can_save=self.canSave,worker_pid=self.process.processId()if self.process else None)
