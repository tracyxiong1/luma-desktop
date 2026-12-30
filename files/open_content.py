"""Send the fixed Files selection to the session Shell; no launch authority."""
import json
import os
from pathlib import Path
from PySide6.QtCore import QObject,Property,Signal,Slot,QTimer
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtGui import QGuiApplication
import secrets


class OpenContent(QObject):
    changed=Signal()
    def __init__(self,browser):
        super().__init__(browser);self.browser=browser;self.socket=None;self.buffer=bytearray();self._message='';self.pending=None;self.terminal=False
        self.press=None;self.last_activation=None
        self.selection_notice = False
        browser.pathChanged.connect(self.clear_selection_notice)

    @Slot(result=str)
    def inputReceipt(self):
        application=QGuiApplication.instance()
        return application.input_receipt()if hasattr(application,'input_receipt')else''

    def selection(self):
        return [dict(uri=Path(row['_path']).as_uri(),identity=dict(row.get('_identity')or{}))for row in self.browser.current.rows if row['_name']in self.browser.current.selection]

    @Slot(int,str,result=str)
    def beginDefault(self,index,receipt):
        self.press=None
        if self.socket or not receipt or not 0<=index<len(self.browser.current.rows):return''
        row=self.browser.current.rows[index]
        if row['directory']:return''
        if row['_name']not in self.browser.current.selection:return''
        sources=self.selection()
        if not sources or len(sources)>64 or any(not row['identity']for row in sources):return''
        handle=secrets.token_hex(16);self.press=(handle,self.browser.current.identity,sources,receipt)
        return handle

    @Slot(str,str)
    def finishDefault(self,handle,receipt):
        press,self.press=self.press,None
        if self.browser._closing:return
        if not press or press[0]!=handle or press[1]!=self.browser.current.identity or press[2]!=self.selection()or not receipt or receipt==press[3]:
            self.browser.tasks.reject_operation('open', 'activation_unavailable')
            self.publish('The original file activation is unavailable. Choose the files again.');return
        self.last_activation=dict(press=press[3],release=receipt)
        self.connect_request(dict(sources=press[2],activation=self.last_activation))

    @Slot()
    def cancelDefault(self):self.press=None

    def terminal_source(self, index):
        target = self.browser.terminal_folder(index)
        if target is None:
            return None
        return dict(uri=Path(target['path']).as_uri(), entry=dict(target['entry']),
                    directory=dict(target['directory']))

    @Slot(int, str, result=str)
    def beginTerminal(self, index, receipt):
        self.press = None
        source = self.terminal_source(index)
        if self.socket is not None or not receipt or source is None:
            return ''
        handle = secrets.token_hex(16)
        self.press = (handle, self.browser.current.identity, source, receipt)
        return handle

    @Slot(int, str, str)
    def finishTerminal(self, index, handle, receipt):
        press, self.press = self.press, None
        if (press is None or press[:3] != (handle, self.browser.current.identity, self.terminal_source(index))
                or not receipt or receipt == press[3]):
            self.publish('The original folder activation is unavailable. Try again.')
            return
        self.connect_request(dict(terminal_folder=press[2], activation=dict(press=press[3], release=receipt)))

    @Slot(int)
    def showTerminal(self, index):
        source = self.terminal_source(index)
        if source is None:
            return
        if self.socket is not None:
            self.publish('Finish or cancel the current application launch first.')
            return
        self.connect_request(dict(terminal_folder=source))

    @Slot(int)
    def activateFolder(self,index):
        if 0<=index<len(self.browser.current.rows)and self.browser.current.rows[index]['directory']:self.browser.activate(index)
        else:
            self.browser.tasks.reject_operation('open', 'input_unavailable')
            self.publish('The original file input is unavailable. Choose the file and try again.')

    @Property(str,notify=changed)
    def message(self):return self._message

    def publish(self, message, *, selection_notice=False):
        self.selection_notice = selection_notice
        self._message = message
        self.changed.emit()
        self.browser.record()

    def clear_selection_notice(self):
        # Navigation invalidates local selection advice, never a launch result.
        if self.selection_notice:
            self.publish('')

    @Slot()
    def showSelected(self):
        if self.browser._closing:return
        if self.socket is not None:self.publish('Finish or cancel Open With before choosing another selection.');return
        rows=[row for row in self.browser.current.rows if row['_name']in self.browser.current.selection]
        if not rows:return
        if len(rows)>64:self.publish('Choose up to 64 files.', selection_notice=True);return
        if any(row['directory']for row in rows):self.publish('Choose files to open with an application.', selection_notice=True);return
        if any(not row.get('_identity')for row in rows):self.publish('The selected files are unavailable. Refresh the folder and choose again.', selection_notice=True);return
        self.connect_request(dict(sources=[dict(uri=Path(row['_path']).as_uri(),identity=row['_identity'])for row in rows]))

    def showPreviewed(self, row, target):
        if self.browser._closing:
            return False
        if self.socket is not None:
            self.publish('Finish or cancel Open With before choosing another selection.')
            return False
        self.connect_request(dict(sources=[dict(uri=Path(row['_path']).as_uri(),
                                               identity=row['_identity'], target_identity=target)]))
        return True

    def connect_request(self,value):
        # Once the shell takes over, observe the chooser or destination
        # window. A previous input rejection no longer describes this request.
        self.browser.tasks.clear_operation_result()
        self.cancel();self.pending=value
        if len(json.dumps(self.pending,ensure_ascii=True).encode())>16384:self.publish('This file selection is too large.', selection_notice=True);return
        peer=QLocalSocket(self);self.socket=peer;self.buffer=bytearray();self.terminal=False
        peer.connected.connect(lambda:self.connected(peer));peer.readyRead.connect(lambda:self.receive(peer))
        peer.errorOccurred.connect(lambda error:self.error(peer,error));peer.disconnected.connect(lambda:self.disconnected(peer))
        peer.connectToServer(str(Path(os.environ['XDG_RUNTIME_DIR'])/'content-open.sock'))
        if 'terminal_folder' in value:
            message = 'Opening Terminal…'
        else:
            message = 'Opening the selected files…' if 'activation' in value else 'Opening application choices…'
        self.publish(message)

    def connected(self,peer):
        if peer is not self.socket:return
        peer.write((json.dumps(self.pending,ensure_ascii=True)+'\n').encode())

    def receive(self,peer):
        if peer is not self.socket:return
        self.buffer.extend(bytes(peer.readAll()))
        if len(self.buffer)>16384:self.cancel();self.publish('The application chooser returned an invalid response.');return
        while b'\n'in self.buffer:
            line,_,self.buffer=self.buffer.partition(b'\n')
            try:value=json.loads(line)
            except ValueError:self.cancel();self.publish('The application chooser returned an invalid response.');return
            if value.get('status')=='closed':self.terminal=True
            self.publish(value.get('message',''))

    def error(self,peer,error):
        if peer is not self.socket:return
        if error==QLocalSocket.PeerClosedError:
            self.receive(peer)
            if not self.terminal:self.publish('Open With closed. Choose the files again to retry.')
            return
        self.publish('The application chooser is unavailable.');self.cancel()

    def disconnected(self,peer):
        if peer is self.socket:self.socket=None;self.pending=None
        peer.deleteLater()

    @Slot()
    def cancel(self):
        peer,self.socket=self.socket,None;self.pending=None
        if peer:peer.abort();peer.deleteLater()
