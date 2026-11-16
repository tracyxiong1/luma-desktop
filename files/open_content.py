"""Send the fixed Files selection to the session Shell; no launch authority."""
import json
import os
from pathlib import Path
from PySide6.QtCore import QObject,Property,Signal,Slot,QTimer
from PySide6.QtNetwork import QLocalSocket


class OpenContent(QObject):
    changed=Signal()
    def __init__(self,browser):
        super().__init__(browser);self.browser=browser;self.socket=None;self.buffer=bytearray();self._message='';self.pending=None;self.terminal=False

    @Property(str,notify=changed)
    def message(self):return self._message

    def publish(self,message):self._message=message;self.changed.emit();self.browser.record()

    @Slot()
    def showSelected(self):
        if self.browser._closing:return
        if self.socket is not None:self.publish('Finish or cancel Open With before choosing another selection.');return
        rows=[row for row in self.browser.current.rows if row['_name']in self.browser.current.selection]
        if not rows:return
        if len(rows)>64:self.publish('Choose up to 64 files.');return
        if any(row['directory']for row in rows):self.publish('Choose files to open with an application.');return
        if any(not row.get('_identity')for row in rows):self.publish('The selected files are unavailable. Refresh the folder and choose again.');return
        self.cancel();self.pending=dict(sources=[dict(uri=Path(row['_path']).as_uri(),identity=row['_identity'])for row in rows])
        if len(json.dumps(self.pending,ensure_ascii=True).encode())>16384:self.publish('This file selection is too large.');return
        peer=QLocalSocket(self);self.socket=peer;self.buffer=bytearray();self.terminal=False
        peer.connected.connect(lambda:self.connected(peer));peer.readyRead.connect(lambda:self.receive(peer))
        peer.errorOccurred.connect(lambda error:self.error(peer,error));peer.disconnected.connect(lambda:self.disconnected(peer))
        peer.connectToServer(str(Path(os.environ['XDG_RUNTIME_DIR'])/'content-open.sock'))
        self.publish('Opening application choices…')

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
