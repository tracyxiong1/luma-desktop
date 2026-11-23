"""Native preview state and bounded image delivery; original files stay in workers."""
import base64
import hashlib
import json
import os
from pathlib import Path
import struct
import sys

from PySide6.QtCore import QObject,Property,QProcess,QTimer,Signal,Slot
from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider
from preview_worker import CLIPBOARD_PNG_BYTES
from scan import display


class Images(QQuickImageProvider):
    def __init__(self):
        super().__init__(QQuickImageProvider.Image)
        self.image=QImage();self.key=''

    def requestImage(self,key,size,requested):
        image=self.image if key==self.key else QImage()
        if size is not None:size.setWidth(image.width());size.setHeight(image.height())
        return image


class Preview(QObject):
    changed=Signal()
    settled=Signal()

    def __init__(self,browser,clipboard):
        super().__init__(browser);self.browser=browser;self.clipboard=clipboard;self.provider=Images()
        self._opened=False;self._process=None;self._workers=set();self._generation=0;self._watchdogs={}
        self._result={};self._name='';self._source=None;self._signature=None
        self._copying=False;self._copy_message=''
        self._kind_hint='';self._pages_hint=0
        self._view_key = None
        self._view_revision = 0
        self._page=0;self._width=1024;self._height=768;self._image_url='';self.closing=False
        self._resize=QTimer(self);self._resize.setSingleShot(True);self._resize.setInterval(100);self._resize.timeout.connect(self.refresh)
        browser.changed.connect(self.selection_changed)
        if clipboard is not None:clipboard.changed.connect(self.cancelCopy)

    @Property(bool,notify=changed)
    def opened(self):return self._opened
    @Property(bool,notify=changed)
    def busy(self):return (self._process is not None and not self._copying) or self._resize.isActive()
    @Property(str,notify=changed)
    def name(self):return self._name
    @Property(str,notify=changed)
    def kind(self):return self._result.get('kind',self._kind_hint)
    @Property(str,notify=changed)
    def status(self):return 'loading'if self.busy else self._result.get('status','')
    @Property(str,notify=changed)
    def message(self):return display(self._copy_message or self._result.get('message',''))
    @Property(bool,notify=changed)
    def canCopyImage(self):
        return self.clipboard is not None and self._opened and not self._copying and self.kind=='image' and self.status=='ready'
    @Property(str,notify=changed)
    def text(self):return self._result.get('text','')
    @Property(str,notify=changed)
    def imageUrl(self):return self._image_url
    @Property(int, notify=changed)
    def viewRevision(self):return self._view_revision
    @Property(int,notify=changed)
    def page(self):return self._page+1
    @Property(int,notify=changed)
    def pages(self):return self._result.get('pages',self._pages_hint)
    @Property(str,notify=changed)
    def details(self):
        value=self._result
        if value.get('kind')=='pdf':return f"Page {self.page} of {self.pages}"
        if value.get('kind')=='image':return f"{value.get('width',0)} × {value.get('height',0)} · {value.get('format','').upper()}"
        if value.get('kind')=='text':return value.get('encoding','')+(' · Limited preview'if value.get('truncated')else '')
        return ''

    @property
    def quiet(self):return not self._workers

    def selected(self):
        tab=self.browser.current
        rows=[row for row in tab.rows if row['_name']in tab.selection]
        if not rows:return None
        focused=tab.rows[tab.selected_row]if 0<=tab.selected_row<len(tab.rows)else None
        return focused if focused in rows else rows[0]

    @staticmethod
    def signature(row):return (row['_path'],tuple(sorted((row.get('_identity')or {}).items())))

    @Slot()
    def showSelected(self):
        if self.closing:return
        row=self.selected()
        if row is None:return
        self._opened=True;self._page=0;self.refresh()

    def selection_changed(self):
        if not self._opened:return
        row=self.selected()
        if row is None:self.close();return
        if not self.browser.busy and self.signature(row)!=self._signature:
            self._page=0;self.refresh()

    @Slot(int,int)
    def viewport(self,width,height):
        width=max(64,min(2048,width));height=max(64,min(2048,height))
        if(width,height)==(self._width,self._height):return
        self._width,self._height=width,height
        if self._opened and not self._copying and self.kind!='text':self._resize.start();self.changed.emit()

    def cancel(self):
        self._resize.stop()
        if self._process:
            process,self._process=self._process,None;process.kill()
        self._copying=False

    @Slot()
    def cancelCopy(self):
        if not self._copying:return
        self.cancel()
        self._copy_message='Image copy cancelled.'
        self.changed.emit()

    @Slot()
    def close(self):
        self.cancel();self._opened=False;self._generation+=1;self._result={};self._image_url='';self._kind_hint='';self._pages_hint=0
        self._view_key = None
        self._copy_message=''
        self.provider.image=QImage();self.provider.key='';self.changed.emit()

    def shutdown(self):self.closing=True;self.close()

    @Slot(int)
    def stepFile(self,distance):
        self.browser.step(distance)

    @Slot(int)
    def stepPage(self,distance):
        self.goToPage(self.page + distance)

    @Slot(int, result=bool)
    def goToPage(self, page):
        if (not self._opened or self.busy or self.browser.busy
                or self.kind != 'pdf' or not 1 <= page <= self.pages):
            return False
        row = self.selected()
        if row is None or self.signature(row) != self._signature:
            return False
        if page != self.page:
            self._page = page - 1
            self.start(row, copy_image=False)
        return True

    @Slot()
    def retry(self):
        self._signature=None;self._copy_message='';self.browser.refresh()

    @Slot()
    def refresh(self):
        if not self._opened or self.closing:return
        row=self.selected()
        if not row or not row.get('_identity'):self.close();return
        self.start(row,copy_image=False)

    @Slot()
    def copyImage(self):
        if not self.canCopyImage or self.browser.busy:return
        row=self.selected()
        if row is None or self.signature(row)!=self._signature:return
        self.start(row,copy_image=True)

    def start(self,row,*,copy_image):
        self.cancel();self._generation+=1;generation=self._generation
        signature=self.signature(row)
        view_key = (signature, self._page)
        if view_key != self._view_key:
            self._view_key = view_key
            self._view_revision += 1
        if signature!=self._signature:self._kind_hint='';self._pages_hint=0;self._copy_message=''
        self._signature=signature;self._name=row['name'];self._source=row['_path']
        if copy_image:
            self._copying=True;self._copy_message='Copying image…'
        else:
            self._result={};self._image_url='';self.provider.image=QImage();self.provider.key=''
        viewport=(self._width,self._height)
        process=QProcess(self);self._process=process;self._workers.add(process)
        buffer=bytearray();stderr=bytearray();timed_out=False;reply_too_large=False
        timer=QTimer(self);timer.setSingleShot(True);timer.setInterval(15000)
        self._watchdogs[process]=timer
        def live():return self._process is process and self._generation==generation and self._opened
        def receive():
            nonlocal reply_too_large
            buffer.extend(bytes(process.readAllStandardOutput()))
            if len(buffer)>32*1024*1024:
                reply_too_large=True
                process.kill();buffer.clear()
        def errors():
            stderr.extend(bytes(process.readAllStandardError()));del stderr[:-4096]
        def timeout():
            nonlocal timed_out
            timed_out=True;process.kill()
        timer.timeout.connect(timeout)
        def retire(code,status):
            if process not in self._workers:return
            receive();errors();timer.stop();timer.deleteLater();self._watchdogs.pop(process,None)
            if live():
                self._process=None;self._copying=False
                try:
                    if timed_out:raise ValueError('Preview took too long. Try another file or retry.')
                    if reply_too_large:raise ValueError('The preview exceeded its reply limit.')
                    if code:raise ValueError('The preview worker stopped. Retry or choose another file.')
                    value=json.loads(buffer)
                    if copy_image:
                        if value.get('status')!='ready':raise ValueError(value.get('message','Image copy failed.'))
                        selected=self.selected()
                        if self.browser.busy or selected is None or self.signature(selected)!=signature:
                            raise ValueError('The selected image changed. Try again.')
                        encoded=base64.b64decode(value['image'],validate=True)
                        if len(encoded)>CLIPBOARD_PNG_BYTES or not encoded.startswith(b'\x89PNG\r\n\x1a\n'):
                            raise ValueError('The worker returned an invalid clipboard image.')
                        self.clipboard.copy_image(encoded)
                        self._copy_message='Image copied.'
                    elif 'image'in value:
                        encoded=base64.b64decode(value.pop('image'),validate=True)
                        if len(encoded)>20*1024*1024 or encoded[:8]!=b'\x89PNG\r\n\x1a\n' or encoded[12:16]!=b'IHDR':
                            raise ValueError('The preview renderer returned an invalid image.')
                        w,h=struct.unpack('>II',encoded[16:24])
                        if not 0<w<=2048 or not 0<h<=2048:raise ValueError('The preview renderer exceeded its pixel limit.')
                        image=QImage.fromData(encoded,'PNG')
                        if image.isNull()or(image.width(),image.height())!=(w,h):raise ValueError('The preview image could not be displayed.')
                        self.provider.image=image;self.provider.key=str(generation)
                        self._image_url='image://preview/'+str(generation)
                    if not copy_image:
                        self._result=value
                        self._kind_hint=value.get('kind',self._kind_hint);self._pages_hint=value.get('pages',self._pages_hint)
                        if value.get("kind")=="text":self._resize.stop()
                except (ValueError,KeyError,TypeError,struct.error)as error:
                    if copy_image:self._copy_message=str(error)or 'Image copy failed.'
                    else:self._result=dict(status='error',message=str(error)or 'This preview could not be displayed.')
                if copy_image and viewport!=(self._width,self._height):self._resize.start()
            self._workers.discard(process);process.deleteLater();self.changed.emit();self.settled.emit()
        def failed(error):
            if error==QProcess.FailedToStart:retire(1,None)
        request=dict(path=row['_path'],identity=row['_identity'],width=self._width,height=self._height,page=self._page,
                     parent_pid=os.getpid(),clipboard=copy_image)
        process.readyReadStandardOutput.connect(receive);process.readyReadStandardError.connect(errors)
        process.finished.connect(retire);process.errorOccurred.connect(failed)
        process.started.connect(lambda:(process.write(json.dumps(request,ensure_ascii=True).encode()+b'\n'),process.closeWriteChannel(),timer.start()))
        process.start(sys.executable,[str(Path(__file__).with_name('preview_worker.py'))]);self.changed.emit()

    def snapshot(self):
        value={k:v for k,v in self._result.items()if k!='text'}
        text=self._result.get('text','')
        return dict(value,status=self.status,kind=self.kind,opened=self.opened,busy=self.busy,generation=self._generation,name=self.name,
            page=self.page,pages=self.pages,image_url=self.imageUrl,text_length=len(text),text_sha256=hashlib.sha256(text.encode()).hexdigest(),text_prefix=text[:512],
            copying=self._copying,copy_message=self._copy_message,
            worker_pid=self._process.processId()if self._process else None,workers=[p.processId()for p in self._workers],request_width=self._width,request_height=self._height,
            watchdogs=[dict(pid=p.processId(),active=t.isActive(),remaining_ms=t.remainingTime())for p,t in self._watchdogs.items()])
