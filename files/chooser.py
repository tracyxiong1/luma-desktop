"""Qt Quick chooser UI for a single portal request."""
import ctypes
from html import escape
import json
import os
from pathlib import Path
import re
import sys

from main import Browser,ROOT,Appearance,OutputObserver,display,shiboken6
from PySide6.QtCore import QObject,Property,Signal,Slot,QProcess,QTimer,QUrl,Qt
from PySide6.QtGui import QGuiApplication,QKeySequence
from PySide6.QtQml import QQmlApplicationEngine
from menu_translations import FilesTranslator
from chooser_batch import names as batch_names
from chooser_identity import decision_fingerprint
from output_observer import show_window_with_work_area
from task_worker import valid_entry_name
from window_placement_client import ForeignParent


def accept_button_label(label):
    """Decode GTK-style mnemonics into plain text, escaped display text and a Qt shortcut."""
    plain, styled = [], []
    shortcut = QKeySequence()
    for index, part in enumerate(re.split(r'_(.)', label, flags=re.DOTALL)):
        text = display(part)
        plain.append(text)
        escaped = escape(text, quote=False)
        if index % 2 and part != '_' and shortcut.isEmpty():
            shortcut = (QKeySequence(Qt.KeyboardModifier.AltModifier | Qt.Key.Key_Ampersand)
                        if part == '&' else QKeySequence.mnemonic('&'+part))
            if not shortcut.isEmpty():
                escaped = '<u>'+escaped+'</u>'
        styled.append(escaped)
    return ''.join(plain), ''.join(styled), shortcut.toString(QKeySequence.SequenceFormat.PortableText)


class ChooserBrowser(Browser):
    def __init__(self, directory, *, multiple_files=False):
        self.filter_rules=[];self.directory_only=False
        self.multiple_files = multiple_files
        super().__init__(directory,tools=False)

    def scanOptions(self):return dict(filter=self.filter_rules,directory_only=self.directory_only)

    def filter_selection(self, rows, selection, focused):
        if not self.multiple_files or len(selection) < 2:
            return selection
        files = {row['_name'] for row in rows if row['_name'] in selection and not row['directory']}
        # A folder-only range keeps its focused folder available for navigation.
        return files or selection.intersection({focused})


class Chooser(QObject):
    changed=Signal()
    languageChanged = Signal()
    finished=Signal()
    selectionRequired = Signal()

    def __init__(self,request):
        super().__init__();self.request=request;self.mode=request.get('mode','open')
        if self.mode not in ('open','save','directory','save-files'):raise ValueError('Unsupported chooser mode')
        default_label = {'open': 'Open', 'save': 'Save', 'directory': 'Select folder', 'save-files': 'Choose folder'}
        self._accept_label, self._accept_styled, self._accept_shortcut = accept_button_label(
            request.get('accept_label') or default_label[self.mode])
        self.files=batch_names(request.get('files'))if self.mode=='save-files'else[]
        current_filter = request.get('current_filter')
        self.filters = request.get('filters', [])
        if not self.filters and current_filter is not None:
            self.filters = [current_filter]
        self.choices=request.get('choices',[]);self.choice_values={}
        if len(self.filters)>64 or len(self.choices)>32:raise ValueError('The chooser request exceeds its limits')
        for title,rules in self.filters:
            if not isinstance(title,str)or len(title)>256 or not 1<=len(rules)<=64:raise ValueError('Invalid file filter')
            for kind,value in rules:
                if kind not in (0,1)or not isinstance(value,str)or not value or len(value)>1024:raise ValueError('Invalid file filter rule')
        for identifier,label,options,selected in self.choices:
            if identifier in self.choice_values or len(options)>64:raise ValueError('Invalid chooser choice')
            identifiers=[key for key,value in options]if options else['false','true']
            if selected not in identifiers:selected=identifiers[0]
            self.choice_values[identifier]=selected
        self.filter_index = self.filters.index(current_filter) if current_filter in self.filters else 0
        folder = request.get('current_folder') or ''
        directory = folder if os.path.isabs(folder) and os.path.isdir(folder) else str(Path.home())
        name = request.get('current_name', '')
        current = request.get('current_file') if self.mode == 'save' else None
        if current and os.path.isabs(current) and os.path.isfile(current):
            directory = os.path.dirname(current)
            name = os.path.basename(current)
        self.browser = ChooserBrowser(directory, multiple_files=self.mode == 'open' and self.multiple)
        self.browser.setParent(self)
        self.browser.filter_rules = self.rules()
        self.browser.directory_only = self.mode in ('directory', 'save-files')
        self._name = name
        self._busy=False;self._message='';self._confirmation=None;self._items=[];self.process=None;self.result=None;self.closing=False
        self._folder_draft = None
        self._allow_editing = False
        self._bind_directory = self.mode == 'directory' and request.get('bind_directory', False)
        self.directory_selection = None
        self.ui={};self.workers=set();self.browser.changed.connect(self.changed);self.changed.connect(self.record)
        self.browser.closeReady.connect(self.closed)

    def rules(self):return self.filters[self.filter_index][1]if self.filters else[]
    @Property(bool,constant=True)
    def diagnostics(self):return bool(os.environ.get('LUMA_CHOOSER_STATE_LOG'))
    @Property(str,constant=True)
    def modeName(self):return self.mode
    @Property(str, notify=languageChanged)
    def title(self):
        defaults = {'open': 'Open file', 'save': 'Save file', 'directory': 'Select folder', 'save-files': 'Save files'}
        return display(self.request.get('title') or self.tr(defaults[self.mode]))

    @Property(str, notify=languageChanged)
    def application(self):
        return display(self.request.get('app_id') or self.tr('Application'))

    @Property(str, notify=languageChanged)
    def acceptLabel(self):
        return self._accept_label if self.request.get('accept_label') else self.tr(self._accept_label)

    @Property(str, notify=languageChanged)
    def acceptStyledLabel(self):
        return self._accept_styled if self.request.get('accept_label') else escape(self.acceptLabel, quote=False)

    @Property(str,constant=True)
    def acceptShortcut(self):return self._accept_shortcut
    @Property(bool, constant=True)
    def canAllowEditing(self):
        return self.mode == 'open' and bool(self.request.get('app_id'))
    @Property(bool, notify=changed)
    def allowEditing(self):
        return self._allow_editing
    @Property(bool,constant=True)
    def multiple(self):return self.mode not in ('save','save-files')and bool(self.request.get('multiple',False))
    @Property(int,constant=True)
    def fileCount(self):return len(self.files)
    @Property('QStringList',notify=changed)
    def reviewNames(self):
        if self.mode!='save-files'or self._confirmation is None:return[]
        return [display(original)+(' → '+display(chosen)if original!=chosen else'')
            for original,chosen in zip(self.files,self._confirmation['names'])]
    @Property(str,notify=changed)
    def reviewFolder(self):return display(self._confirmation['canonical'])if self.mode=='save-files'and self._confirmation else''
    @Property(str,notify=changed)
    def fileName(self):return display(self._name)
    @Property(str,notify=changed)
    def message(self):return display(self._message)
    @Property(bool,notify=changed)
    def busy(self):return self._busy
    @Property(bool,notify=changed)
    def confirming(self):return self._confirmation is not None
    @Property(bool, notify=changed)
    def creatingFolder(self):return self._folder_draft is not None
    @Property(bool, notify=changed)
    def canCreateFolder(self):
        return (self.mode != 'open' and not self.busy and not self.confirming and not self.creatingFolder
                and not self.browser.busy and self.browser.canCreateFolder)
    @Property(bool,notify=changed)
    def closeReady(self):return self.closing and self.browser.closingReady and not self.workers
    @Property('QStringList',constant=True)
    def filterNames(self):return [display(f[0])for f in self.filters]
    @Property(int,notify=changed)
    def filterIndex(self):return self.filter_index
    @Property('QVariantList',constant=True)
    def choiceOptions(self):return [dict(id=i,label=display(l),options=[dict(id=k,label=display(v))for k,v in o],selected=self.choice_values[i])for i,l,o,s in self.choices]

    @Slot(str)
    def setFileName(self,value):self._name=value;self._confirmation=None;self.changed.emit()
    @Slot(int)
    def setFilter(self,index):
        if 0<=index<len(self.filters)and self.filter_index!=index:
            self.filter_index=index;self.browser.filter_rules=self.rules();self.browser.refresh();self.changed.emit()
    @Slot(str,str)
    def setChoice(self,identifier,value):
        options=next((o for i,l,o,s in self.choices if i==identifier),None)
        if options is None:return
        if value in([k for k,v in options]if options else['false','true']):self.choice_values[identifier]=value;self.changed.emit()
    @Slot(bool)
    def setAllowEditing(self, enabled):
        if self.canAllowEditing and not self.busy and not self.closing and self._allow_editing != enabled:
            self._allow_editing = enabled
            self.changed.emit()
    @Slot(int,int)
    def pick(self,index,modifiers):
        if self.busy:return
        self.browser.pick(index,modifiers if self.multiple else 0)
        self.update_save_name(index)

    @Slot(int, int)
    def stepSelection(self, distance, modifiers):
        if self.busy or self.browser.busy or self.confirming:
            return
        self.browser.stepModified(distance, modifiers if self.multiple else 0)
        self.update_save_name(self.browser.selectedRow)

    @Slot(str, bool, result=bool)
    def pickNamePrefix(self, prefix, include_current):
        if self.busy or self.confirming or not self.browser.pickNamePrefix(prefix, include_current):
            return False
        self.update_save_name(self.browser.selectedRow)
        return True

    def update_save_name(self, index):
        rows = self.browser.current.rows
        if self.mode == 'save' and 0 <= index < len(rows) and not rows[index]['directory']:
            self._name = rows[index]['_name']
            self.changed.emit()
    @Slot(int, bool)
    def activate(self, index, keep_selection):
        tab = self.browser.current
        if self.busy or self.browser.busy or not 0 <= index < len(tab.rows):
            return
        entry = tab.rows[index]
        if entry['directory']:
            self.browser.activate(index)
        elif self.mode not in ('directory', 'save-files'):
            if not (keep_selection and self.multiple):
                self.pick(index, 0)
            self.accept(False)

    @Slot()
    def selectAll(self):
        if not self.multiple:return
        self.browser.set_selection({row['_name'] for row in self.browser.current.rows
                                    if row['readable'] and row['directory'] == (self.mode == 'directory')})

    @Slot(bool)
    def accept(self,current_folder=False):
        if self.busy or self.browser.busy or self.creatingFolder:return
        self._confirmation=None
        tab=self.browser.current
        if self.mode=='save':
            if not self._name or self._name in('.','..')or '/'in self._name or '\0'in self._name:
                self._message='Enter a file name without a path.';self.changed.emit();return
            items = [dict(path=os.path.join(tab.path, self._name), directory_identity=tab.directory_identity)]
        elif self.mode in ('directory','save-files')and current_folder:
            items = [dict(path=tab.path, directory_identity=tab.directory_identity)]
        else:
            items=[dict(path=row['_path'],identity=row['_identity'])for row in tab.rows if row['_name']in tab.selection and row.get('_identity')]
            if self.mode in ('directory', 'save-files'):
                folders = {row['_path']: row.get('_directory_identity') or row['_identity']
                           for row in tab.rows if row['_name'] in tab.selection and row.get('_identity')}
                for item in items:
                    item['directory_identity'] = folders[item['path']]
            if not self.multiple and len(items)>1:items=[]
            if self.mode=='open'and len(items)==1 and any(row['directory']and row['_path']==items[0]['path']for row in tab.rows):
                self.browser.go(items[0]['path']);return
        if not items:
            self._message = 'Choose an item first.'
            self.changed.emit()
            self.selectionRequired.emit()
            return
        self._items=items;self.validate()

    @Slot(bool)
    def confirm(self,yes):
        if yes and self._confirmation is not None:self.validate(self._confirmation)
        else:self._confirmation=None;self.changed.emit()

    @Slot()
    def prepareFolder(self):
        if not self.canCreateFolder:
            return
        tab = self.browser.current
        self._folder_draft = dict(folder=tab.path, folder_identity=tab.directory_identity)
        self._message = ''
        self.changed.emit()

    @Slot(str, result=bool)
    def validFolderName(self, name):
        return valid_entry_name(name)

    @Slot(str)
    def createFolder(self, name):
        if not self.creatingFolder or self.busy or not valid_entry_name(name):
            return
        request = dict(self._folder_draft, mode='create-folder', name=name)
        self.run_worker(request, 'Could not confirm folder creation. Refresh the folder before trying again.')

    @Slot()
    def dismissFolder(self):
        if self.creatingFolder and not self.busy:
            self._folder_draft = None
            self._message = ''
            self.changed.emit()

    def validate(self,confirmation=None):
        request=dict(mode=self.mode,items=self._items)
        if self._allow_editing:
            request['writable'] = True
        if self._bind_directory:request['bind_directory'] = True
        if self.mode=='save-files':request['files']=self.files
        if confirmation is not None:request['confirmation']=confirmation
        self.run_worker(request, 'The selection could not be checked. Retry or cancel.')

    def run_worker(self, request, failure):
        if self.closing:return
        self._busy=True;self._message='';self._confirmation=None
        request['parent_pid'] = os.getpid()
        process=QProcess(self);self.process=process;self.workers.add(process)
        buffer=bytearray();timer=QTimer(process);timer.setSingleShot(True);timer.setInterval(15000);timed_out=False
        def timeout():
            nonlocal timed_out
            timed_out=True;process.kill()
        timer.timeout.connect(timeout)
        def receive():
            buffer.extend(bytes(process.readAllStandardOutput()))
            if len(buffer)>262144:buffer.clear();process.kill()
        def retire(code,status):
            if process not in self.workers:return
            receive();timer.stop();self.workers.remove(process);self.process=None;self._busy=False
            if not self.closing:
                try:
                    if code or timed_out:raise ValueError(failure)
                    result=json.loads(buffer)
                    if request['mode'] == 'create-folder':
                        if result['status'] != 'created':
                            raise ValueError(result.get('message', failure))
                        self._folder_draft = None
                        self.browser.navigate(result['path'])
                    elif result['status']=='accepted':
                        if self._bind_directory:
                            self.directory_selection = result['directory']
                        writable = self.mode in ('save', 'save-files') or request.get('writable', False)
                        results=dict(uris=result['uris'],choices=[[i,self.choice_values[i]]for i,l,o,s in self.choices],writable=writable)
                        if self.filters:results['current_filter']=self.filters[self.filter_index]
                        self.finish(0,results,fingerprint=decision_fingerprint(result))
                    elif result['status']=='confirm':self._confirmation=result['confirmation']
                    else:self._message=result.get('message','Choose another item.')
                except(ValueError,KeyError,TypeError)as error:self._message=str(error)
            process.deleteLater();self.changed.emit();self.closed()
        process.readyReadStandardOutput.connect(receive);process.finished.connect(retire)
        process.errorOccurred.connect(lambda error:retire(1,None)if error==QProcess.FailedToStart else None)
        process.started.connect(lambda:(process.write(json.dumps(request,ensure_ascii=True).encode()+b'\n'),process.closeWriteChannel(),timer.start()))
        process.start(sys.executable,[str(Path(__file__).with_name('chooser_validate.py'))]);self.changed.emit()

    @Slot()
    def cancel(self):self.finish(1,{})
    def finish(self,response,results,*,fingerprint=None):
        if self.closing:return
        self.result=dict(response=response,results=results);self.closing=True
        if fingerprint is not None:
            self.result['fingerprint'] = fingerprint
        for process in tuple(self.workers):process.kill()
        self.browser.shutdown();self.changed.emit();self.closed()
    def closed(self):
        if self.closing and self.browser.closingReady and not self.workers:self.finished.emit()
    @Slot('QVariantMap')
    def recordUi(self,value):self.ui=value;self.record()
    def record(self):
        destination=os.environ.get('LUMA_CHOOSER_STATE_LOG')
        if not destination:return
        tab=self.browser.current
        value=dict(mode=self.mode,app_id=self.request.get('app_id'),path=tab.path,rows=[dict(row,selected=row['_name']in tab.selection)for row in tab.rows],generation=self.browser._generation,
            browser_busy=self.browser.busy,selected=self.browser.selectedRow,reader_pid=self.browser._process.processId()if self.browser._process else None,
            busy=self.busy,confirmation=self._confirmation,message=self.message,filter_index=self.filter_index,choices=self.choice_values,file_name=self.fileName,files=self.files,review_names=self.reviewNames,ui=self.ui)
        p=Path(destination);temporary=p.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=True));temporary.replace(p)


def load_chooser_window(chooser, appearance, outputs):
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    appearance.bind_engine(engine)
    appearance.languageChanged.connect(chooser.languageChanged)
    appearance.languageChanged.connect(chooser.browser.retranslate)
    context.setContextProperty('chooser', chooser)
    context.setContextProperty('browser', chooser.browser)
    context.setContextProperty('outputs', outputs)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('Chooser.qml'))))
    if not engine.rootObjects():
        shiboken6.delete(engine)
        return None
    window = engine.rootObjects()[0]
    chooser.browser.window = window
    return engine, window


def main():
    # Luma draws the title bar and resize frame inside the window.
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    parent=os.getppid()
    if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:return 1
    line=sys.stdin.buffer.readline(65537)
    if len(line)>65536:raise ValueError('The chooser request exceeds 64 KiB')
    request=json.loads(line)
    if descriptor := os.environ.pop('LUMA_FILE_CHOOSER_SOCKET', None):
        fd = int(descriptor)
        if request.get('x11_parent'):
            os.set_inheritable(fd, False)
            os.environ['WAYLAND_SOCKET'] = descriptor
        else:
            os.close(fd)
    app=QGuiApplication(sys.argv);app.setApplicationName('Luma File Chooser');app.setDesktopFileName('org.luma.FileChooser')
    appearance=Appearance(app, translator=FilesTranslator);outputs=OutputObserver(app);chooser=Chooser(request)
    loaded = load_chooser_window(chooser, appearance, outputs)
    if loaded is None:
        return 1
    engine, window = loaded
    chooser.finished.connect(app.quit)
    parent = ForeignParent(request.get('parent_window', ''))
    if (parent.handle or request.get('x11_parent')) and request.get('modal', True):
        window.setModality(Qt.WindowModality.WindowModal)

    show_window_with_work_area(window, outputs.changed, lambda: outputs.workArea, on_show=parent.attach)
    try:
        app.exec();print(json.dumps(chooser.result or dict(response=1,results={}),ensure_ascii=True),flush=True)
    finally:
        shiboken6.delete(engine)
        parent.close()
    return 0


if __name__=='__main__':raise SystemExit(main())
