"""Read-only text, raster image and PDF preview in a disposable bounded process."""
import base64
import codecs
import ctypes
import json
import math
import os
from pathlib import Path
import resource
import stat
import sys

ROOT=Path(__file__).resolve().parents[1]
MAX_FILE=64*1024*1024
TEXT_BYTES=256*1024
TEXT_CHARS=100000
MAX_SOURCE_PIXELS=64*1024*1024
MAX_RENDER=2048
FORMATS={'png','jpeg','jpg','webp','gif','bmp','tiff','tif','ico','pbm','pgm','ppm','xbm','xpm'}


def identity(s):return dict(dev=s.st_dev,ino=s.st_ino,mode=s.st_mode,size=s.st_size,mtime=s.st_mtime_ns,ctime=s.st_ctime_ns)


def qt():
    sys.path.insert(0,str(ROOT/'scripts'))
    from qt_runtime import preload_python_gui
    preload_python_gui()
    from PySide6.QtCore import QCoreApplication
    global APP
    APP=QCoreApplication.instance()or QCoreApplication([])


def png_result(image,**metadata):
    from PySide6.QtCore import QBuffer,QByteArray,QIODevice
    encoded=QByteArray();out=QBuffer(encoded);out.open(QIODevice.WriteOnly)
    if not image.save(out,'PNG'):raise ValueError('The preview image could not be encoded.')
    data=bytes(encoded)
    if len(data)>20*1024*1024:raise ValueError('The preview image exceeds its output limit.')
    return dict(status='ready',image=base64.b64encode(data).decode(),render_width=image.width(),render_height=image.height(),**metadata)


def raster(data,width,height,format_name):
    from PySide6.QtCore import QBuffer,QByteArray,QIODevice,QSize,Qt
    from PySide6.QtGui import QImageReader
    buffer=QBuffer();buffer.setData(QByteArray(data));buffer.open(QIODevice.ReadOnly)
    reader=QImageReader(buffer,QByteArray(format_name.encode()));reader.setAutoTransform(True);QImageReader.setAllocationLimit(128)
    size=reader.size()
    if size.width()<=0 or size.height()<=0:raise ValueError('This image has invalid dimensions.')
    if size.width()*size.height()>MAX_SOURCE_PIXELS:raise ValueError('This image exceeds the 64 megapixel preview limit.')
    if size.width()>width or size.height()>height:reader.setScaledSize(size.scaled(QSize(width,height),Qt.KeepAspectRatio))
    image=reader.read()
    if image.isNull():raise ValueError('This image could not be decoded: '+reader.errorString())
    if image.width()>width or image.height()>height:image=image.scaled(width,height,Qt.KeepAspectRatio,Qt.SmoothTransformation)
    return png_result(image,kind='image',width=size.width(),height=size.height(),format=format_name,
                      message='First frame' if reader.supportsAnimation()else '')


def pdf(data,width,height,page_index):
    sys.path.insert(0,str(ROOT/'scripts'))
    from preview_runtime import verify
    directory=verify();sys.path.insert(0,str(directory))
    import pypdfium2 as pdfium
    from PySide6.QtGui import QImage
    if pdfium.PDFIUM_INFO.flags:raise ValueError('The PDF preview runtime has unexpected features.')
    document=None;page=None;bitmap=None
    try:
        document=pdfium.PdfDocument(data)
        count=len(document)
        if not 0<=page_index<count:raise ValueError('This PDF page is outside the document.')
        page=document[page_index];pw,ph=page.get_size()
        if not math.isfinite(pw*ph)or min(pw,ph)<=0:raise ValueError('This PDF page has invalid dimensions.')
        scale=min(width/pw,height/ph)
        bitmap=page.render(scale=scale,force_bitmap_format=pdfium.raw.FPDFBitmap_BGRA,fill_color=(255,255,255,255),may_draw_forms=False)
        if bitmap.width>MAX_RENDER or bitmap.height>MAX_RENDER:raise ValueError('This PDF page exceeds the render limit.')
        image=QImage(bitmap.buffer,bitmap.width,bitmap.height,bitmap.stride,QImage.Format_ARGB32).copy()
        return png_result(image,kind='pdf',page=page_index,pages=count,width=pw,height=ph,message='',renderer=str(pdfium.PDFIUM_INFO))
    finally:
        if bitmap is not None:bitmap.close()
        if page is not None:page.close()
        if document is not None:document.close()


def text(data,total):
    encoding='utf-8';bom=0
    if data.startswith(codecs.BOM_UTF16_LE):encoding='utf-16-le';bom=2
    elif data.startswith(codecs.BOM_UTF16_BE):encoding='utf-16-be';bom=2
    elif data.startswith(codecs.BOM_UTF8):bom=3
    if encoding=='utf-8':
        if b'\0'in data:return dict(status='unsupported',kind='binary',message='Preview is not available for this file type.')
        controls=sum(c<32 and c not in (9,10,13)for c in data)
        if controls>max(4,len(data)//100):return dict(status='unsupported',kind='binary',message='Preview is not available for this file type.')
    limited=len(data)>TEXT_BYTES or total>len(data)
    prefix=data[:TEXT_BYTES]
    decoder=codecs.getincrementaldecoder(encoding)(errors='replace')
    value=decoder.decode(prefix[bom:],final=not limited)
    truncated=limited or len(value)>TEXT_CHARS
    value=value[:TEXT_CHARS]
    value=''.join(c if (ord(c)>=32 and ord(c)!=127)or c in '\n\r\t'else '\\x'+format(ord(c),'02x')for c in value)
    truncated=truncated or len(value)>TEXT_CHARS
    value=value[:TEXT_CHARS]
    return dict(status='ready',kind='text',text=value,encoding=encoding,truncated=truncated,
                message='Preview limited to the first 256 KiB / 100,000 characters.' if truncated else ('Some bytes could not be decoded.'if '\ufffd'in value else ''))


def preview(request):
    path=request['path'];before=identity(os.lstat(path))
    if before!=request['identity']:raise ValueError('The selected item changed. Refresh the folder and try again.')
    fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK)
    try:
        target=identity(os.fstat(fd))
        if not stat.S_ISREG(target['mode']):return dict(status='unsupported',kind='special',message='Preview is available for regular files only.')
        if identity(os.lstat(path))!=before:raise ValueError('The selected item changed while opening it.')
        head=bytearray();head_limit=min(target['size'],TEXT_BYTES+4)
        while len(head)<head_limit:
            part=os.read(fd,head_limit-len(head))
            if not part:break
            head.extend(part)
        head=bytes(head)
        width=max(64,min(MAX_RENDER,int(request.get('width',1024))));height=max(64,min(MAX_RENDER,int(request.get('height',768))))
        try:
            qt()
            from PySide6.QtCore import QBuffer,QByteArray,QIODevice
            from PySide6.QtGui import QImageReader
            probe=QBuffer();probe.setData(QByteArray(head));probe.open(QIODevice.ReadOnly)
            image_format=bytes(QImageReader.imageFormat(probe)).decode()
            is_pdf=head.lstrip().startswith(b'%PDF-')
            if is_pdf or image_format:
                if target['size']>MAX_FILE:raise ValueError('This file exceeds the 64 MiB image/PDF preview limit.')
                if image_format and image_format not in FORMATS:
                    result=dict(status='unsupported',kind='image',message='Preview is not available for this image format.')
                else:
                    data=bytearray(head)
                    while len(data)<target['size']:
                        chunk=os.read(fd,min(1024*1024,target['size']-len(data)))
                        if not chunk:break
                        data.extend(chunk)
                    result=pdf(bytes(data),width,height,int(request.get('page',0))) if is_pdf else raster(bytes(data),width,height,image_format)
            else:result=text(head,target['size'])
        except Exception as error:
            result=dict(status='error',message=str(error)or 'This preview could not be read.')
        if identity(os.fstat(fd))!=target or identity(os.lstat(path))!=before:
            raise ValueError('The file changed while its preview was being read. Try again.')
        return dict(result,source_identity=before,target_identity=target,bytes_read=os.lseek(fd,0,os.SEEK_CUR))
    finally:os.close(fd)


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5))
    resource.setrlimit(resource.RLIMIT_AS,(1536*1024*1024,1536*1024*1024))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64))
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.prctl(1,9,0,0,0):raise OSError('Could not supervise the preview process')
    line=sys.stdin.buffer.readline(65537)
    if len(line)>65536:raise ValueError('The preview request exceeds its limit.')
    request=json.loads(line)
    if os.getppid()!=request['parent_pid']:return 1
    try:result=preview(request)
    except Exception as error:result=dict(status='error',message=str(error)or 'This preview could not be read.')
    print(json.dumps(result,ensure_ascii=True),flush=True)
    return 0


if __name__=='__main__':raise SystemExit(main())
