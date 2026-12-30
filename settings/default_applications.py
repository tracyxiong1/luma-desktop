"""Asynchronous default application preferences for the native Settings app."""
import json
from pathlib import Path
import sys
from PySide6.QtCore import QObject,Property,QProcess,QTimer,Signal,Slot

ROOT=Path(__file__).resolve().parents[1]


class DefaultApplications(QObject):
    changed=Signal()
    typesChanged=Signal()
    closeReady=Signal()

    def __init__(self,parent=None):
        super().__init__(parent)
        self._types=[];self._query='';self._mime='';self._handlers=[];self._chosen='';self._default='';self._default_name=''
        self._mime_types = []
        self._has_override = False
        self._catalog_selection = ''
        self._snapshot=None;self._message='';self._error=False;self._loaded=False;self._closing=False
        self.process=None;self.workers=set();self.command='';self.output=bytearray();self._generation=0;self.last={}
        self.timer=QTimer(self);self.timer.setSingleShot(True);self.timer.setInterval(15000);self.timer.timeout.connect(self.timeout)

    @Property(bool,notify=changed)
    def busy(self):return self.process is not None
    @Property(bool,notify=changed)
    def saving(self):return self.busy and self.command in ('save', 'clear')
    @Property(bool,notify=changed)
    def closing(self):return self._closing
    @Property(str,notify=changed)
    def query(self):return self._query
    @Property(bool,notify=typesChanged)
    def catalogReady(self):return self._loaded
    @Property('QVariantList',notify=typesChanged)
    def types(self):
        query=self._query.casefold()
        result = []
        for row in self._types:
            label = self.type_label(row)
            if query in row['mime_type'].casefold() or query in row['label'].casefold() or query in label.casefold():
                result.append(dict(row, label=label) if label != row['label'] else row)
        return result

    def type_label(self, row):
        # Only the built-in link groups are our labels. Other descriptions come from GIO.
        return self.tr(row['label']) if row.get('grouped') else row['label']

    @Property(str,notify=changed)
    def mimeType(self):return self._mime
    @Property('QStringList',notify=changed)
    def mimeTypes(self):return self._mime_types
    @Property(str,notify=changed)
    def typeLabel(self):
        return next((self.type_label(row) for row in self._types if row['mime_type'] == self._mime), '')
    @Property('QVariantList',notify=changed)
    def handlers(self):return self._handlers
    @Property(int,notify=changed)
    def applicationIndex(self):return next((i for i,row in enumerate(self._handlers)if row['desktop_id']==self._chosen),-1)
    @Property(str,notify=changed)
    def defaultName(self):
        return self._default_name if self._default else self.tr(self._default_name)
    @Property(str,notify=changed)
    def message(self):return self._message
    @Property(bool,notify=changed)
    def error(self):return self._error
    @Property(int,notify=changed)
    def generation(self):return self._generation
    @Property(bool,notify=changed)
    def showResult(self):return bool(self._message)and((not self.busy and(self.command in ('save', 'clear') or self._error))or(self.saving and self._closing))
    @Property(bool,notify=changed)
    def canSave(self):return bool(not self.busy and not self._closing and self._snapshot is not None and self._mime and self._chosen and self._chosen!=self._default and any(row['desktop_id']==self._chosen for row in self._handlers))

    @Property(bool, notify=changed)
    def canClearOverride(self):
        return not self.busy and not self._closing and self._snapshot is not None and self._has_override

    def publish(self,message=None,error=False):
        if message is not None:self._message=message;self._error=error
        self.changed.emit()

    @Slot(str)
    def setQuery(self,value):
        if self._closing:return
        self._query=value[:256];self.typesChanged.emit();self.publish()

    @Slot()
    def activate(self):
        if not self._loaded and not self.busy and not self._closing:self.reload()

    @Slot(str, str)
    def showType(self, mime, query):
        if self.saving or self._closing:
            return
        self.setQuery(query)
        if not self._loaded or (self.busy and self.command == 'catalog'):
            self._catalog_selection = mime
            self.activate()
        else:
            self.selectMime(mime)

    @Slot()
    def reload(self):
        if self.saving or self._closing:return
        self._snapshot=None;self._handlers=[];self._chosen='';self._default='';self._default_name=''
        self._mime_types = []
        self.start(dict(command='catalog'),'Loading file and link types…')

    @Slot(str)
    def selectMime(self,mime):
        if self.saving or self._closing or not any(row['mime_type']==mime for row in self._types):return
        self._mime=mime;self._snapshot=None;self._handlers=[];self._chosen='';self._default='';self._default_name=''
        self._mime_types = []
        self.start(dict(command='describe',mime_type=mime),'Finding applications…')

    @Slot(int)
    def selectApplication(self,index):
        if self.busy or self._closing or not 0<=index<len(self._handlers):return
        self._chosen=self._handlers[index]['desktop_id']
        self.publish(''if self._snapshot is not None else None)

    @Slot()
    def save(self):
        if not self.canSave:return
        chosen=next(row for row in self._handlers if row['desktop_id']==self._chosen)
        self.start(dict(command='save',mime_type=self._mime,desktop_id=chosen['desktop_id'],
            entry_fingerprint=chosen['entry_fingerprint'],snapshot=self._snapshot),'Saving default application…')

    @Slot()
    def clearOverride(self):
        if self.canClearOverride:
            self.start(dict(command='clear', mime_type=self._mime, snapshot=self._snapshot),
                       'Clearing default override…')

    def start(self,request,message):
        old=self.process
        if old:old.kill()
        self._generation+=1;generation=self._generation
        process=QProcess(self);self.process=process;self.workers.add(process);self.command=request['command'];self.output=bytearray()
        encoded=(json.dumps(request,ensure_ascii=True)+'\n').encode()
        if len(encoded)>16384:
            self.workers.remove(process);self.process=None;process.deleteLater();self.publish('This preference request is too large.',True);return
        process.setProgram(sys.executable);process.setArguments([str(ROOT/'scripts/default_applications_worker.py')])
        process.readyReadStandardOutput.connect(lambda:self.read(process));process.readyReadStandardError.connect(lambda:process.readAllStandardError())
        process.finished.connect(lambda code,status:self.finished(process,generation,request,code,status))
        process.errorOccurred.connect(lambda error:self.failed_start(process,generation,request,error))
        process.started.connect(lambda:(process.write(encoded),process.closeWriteChannel()))
        process.started.connect(self.changed.emit)
        self.last=dict(generation=generation,command=request['command'],mime_type=request.get('mime_type',''))
        self.timer.start();process.start();self.publish(message)

    def read(self,process):
        if process is not self.process:process.readAllStandardOutput();return
        self.output.extend(bytes(process.readAllStandardOutput()))
        if len(self.output)>8*1024*1024:process.kill()

    def failed_start(self,process,generation,request,error):
        if error==QProcess.FailedToStart:self.finished(process,generation,request,-1,QProcess.CrashExit)

    def timeout(self):
        if self.process:self.process.kill()

    def finished(self,process,generation,request,code,status):
        if process not in self.workers:return
        self.workers.remove(process)
        current=process is self.process and generation==self._generation
        if current:
            self.read(process);self.process=None;self.timer.stop()
            try:
                if code or status!=QProcess.NormalExit:
                    raise ValueError('The preference change could not be confirmed. Reload to check the actual default.'
                                     if request['command'] in ('save', 'clear')
                                     else 'Could not read default applications. Reload to try again.')
                result=json.loads(self.output)
                if request['command']=='catalog':
                    if result.get('status')!='ready':raise ValueError(result.get('message','Could not read file and link types.'))
                    self._types=result['types'];self._loaded=True;self.typesChanged.emit()
                    requested = self._catalog_selection or self._mime
                    self._catalog_selection = ''
                    selected = requested if any(row['mime_type'] == requested for row in self._types) else 'text/plain'
                    if not any(row['mime_type']==selected for row in self._types):selected=self._types[0]['mime_type']if self._types else''
                    self.publish('')
                    if selected and not self._closing:self.selectMime(selected)
                elif request['command'] in ('describe', 'clear'):
                    clearing = request['command'] == 'clear'
                    expected_status = 'cleared' if clearing else 'ready'
                    if result.get('status') != expected_status or result.get('mime_type') != request['mime_type']:
                        raise ValueError(result.get('message', 'The type reply changed. Reload to try again.'))
                    if clearing and (result['mime_types'] != self._mime_types or result['has_override']):
                        raise ValueError('The clear reply does not match the selected types. Reload to check the actual default.')
                    self._handlers=result['handlers'];self._default=result.get('default')or'';self._snapshot=result.get('snapshot')
                    self._mime_types = result['mime_types']
                    self._has_override = result['has_override']
                    self._chosen=self._default if any(row['desktop_id']==self._default for row in self._handlers)else(self._handlers[0]['desktop_id']if self._handlers else'')
                    empty_default = 'Different HTTP and HTTPS defaults' if result['mixed_defaults'] else 'No available default'
                    self._default_name=next((row['name']for row in self._handlers if row['desktop_id']==self._default),empty_default)
                    unavailable = ('No installed application can open both HTTP and HTTPS links.' if len(self._mime_types) > 1
                                   else 'No installed application can open this type.')
                    notice = 'Default override cleared.' if clearing else ('' if self._handlers else unavailable)
                    self.publish(result.get('preference_error') or notice, bool(result.get('preference_error')))
                else:
                    if result.get('status')!='saved':raise ValueError(result.get('message','Could not save the default application.'))
                    if result.get('desktop_id')!=request['desktop_id']or result.get('mime_types')!=self._mime_types:raise ValueError('The preference reply does not match the original choice. Reload to check the actual default.')
                    self._snapshot=result['snapshot'];self._default=request['desktop_id'];self._default_name=next(row['name']for row in self._handlers if row['desktop_id']==self._default)
                    self._has_override = True
                    self.publish('Default application saved.')
            except (ValueError,KeyError,TypeError,StopIteration)as error:
                self._snapshot=None;self.publish(str(error)[:256],True)
        process.deleteLater()
        if self._closing and not self.workers:QTimer.singleShot(0,self.closeReady.emit)

    @Slot(result=bool)
    def requestClose(self):
        self._closing=True
        for process in tuple(self.workers):
            if not(process is self.process and self.saving):process.kill()
        if self.workers:
            if self.saving:self.publish('Finishing the requested preference change…')
            else:self.publish('Closing…')
            return False
        return True

    def state(self):return dict(busy=self.busy,saving=self.saving,closing=self._closing,mime_type=self._mime,query=self._query,
        type_count=len(self._types),filtered_types=self.types,handlers=self._handlers,chosen=self._chosen,default=self._default,
        default_name=self._default_name,can_save=self.canSave,can_clear_override=self.canClearOverride,message=self._message,error=self._error,
        worker_pid=self.process.processId()if self.process else None,workers=len(self.workers),generation=self._generation,last=self.last)
