"""Viewport-scoped raster thumbnails decoded by the Files preview worker."""
import base64
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from threading import Lock

from PySide6.QtCore import QObject, Property, QProcess, QTimer, Signal, Slot
from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider

from preview_worker import FORMATS, THUMBNAIL_EDGE, THUMBNAIL_MAX_FILE


MAX_THUMBNAILS = 256
MAX_VISIBLE_ROWS = 1024
MAX_WORKERS = 2
MAX_REPLY = 256 * 1024


def thumbnail_request(row):
    if row['directory'] or not row['readable'] or row['unavailable']:
        return None
    source = row.get('_identity')
    target = row.get('_target_identity') if row['link'] else source
    if (target is None or not stat.S_ISREG(target['mode']) or target['size'] > THUMBNAIL_MAX_FILE
            or os.path.splitext(row['_name'])[1].lower().removeprefix('.') not in FORMATS):
        return None
    request = dict(path=row['_path'], identity=source, listed_target_identity=target, thumbnail=True)
    payload = json.dumps(request, sort_keys=True).encode('ascii')
    return hashlib.sha256(payload).hexdigest(), request


class ThumbnailImages(QQuickImageProvider):
    def __init__(self, thumbnails):
        super().__init__(QQuickImageProvider.Image)
        self.thumbnails = thumbnails

    def requestImage(self, key, size, requested):
        image = self.thumbnails.image(key)
        if size is not None:
            size.setWidth(image.width())
            size.setHeight(image.height())
        return image


@dataclass
class Decode:
    process: QProcess
    reply: bytearray | None = field(default_factory=bytearray)
    cancelled: bool = False


class Thumbnails(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._revision = 0
        self._viewports = OrderedDict()
        self._wanted = {}
        self._workers = {}
        self._cache = OrderedDict()
        self._lock = Lock()
        self._stopped = False

    @Property(int, notify=changed)
    def revision(self):
        return self._revision

    @Slot(str, int, result=str)
    def source(self, key, _revision):
        with self._lock:
            return f'image://file-thumbnails/{key}' if self._cache.get(key) is not None else ''

    def image(self, key):
        with self._lock:
            image = self._cache.get(key)
            return QImage(image) if image is not None else QImage()

    @Slot(result='QVariantMap')
    def diagnostics(self):
        return dict(requested=len(self._wanted), running=len(self._workers), cached=len(self._cache))

    @Slot(QObject, int, int)
    def viewport(self, browser, first, end):
        slot = browser.window_slot
        requests = {}
        if first >= 0:
            for row in browser.current.rows[first:min(end, first + MAX_VISIBLE_ROWS)]:
                candidate = thumbnail_request(row)
                if candidate is not None:
                    key, request = candidate
                    requests[key] = request
                    if len(requests) == MAX_THUMBNAILS:
                        break
        if requests == self._viewports.get(slot, {}):
            return
        if requests:
            self._viewports[slot] = requests
            self._viewports.move_to_end(slot, last=False)
        else:
            self._viewports.pop(slot, None)
        self.update_wanted()

    def discard(self, slot):
        if self._viewports.pop(slot, None) is not None:
            self.update_wanted()

    def update_wanted(self):
        wanted = {}
        for requests in self._viewports.values():
            for key, request in requests.items():
                wanted[key] = request
                if len(wanted) == MAX_THUMBNAILS:
                    break
            if len(wanted) == MAX_THUMBNAILS:
                break
        self._wanted = wanted
        for key, job in tuple(self._workers.items()):
            if key not in wanted and not job.cancelled:
                job.cancelled = True
                job.process.kill()
        self.fill_workers()

    def fill_workers(self):
        if self._stopped:
            return
        for key, request in tuple(self._wanted.items()):
            if len(self._workers) >= MAX_WORKERS:
                break
            if key not in self._workers and key not in self._cache:
                self.start(key, request)

    def start(self, key, request):
        process = QProcess(self)
        process.setStandardErrorFile(QProcess.nullDevice())
        job = self._workers[key] = Decode(process)
        timeout = QTimer(process, singleShot=True, interval=4000)

        def send():
            process.write(json.dumps(dict(request, parent_pid=os.getpid())).encode('ascii') + b'\n')
            process.closeWriteChannel()

        def receive():
            data = process.readAllStandardOutput()
            if not job.cancelled and job.reply is not None:
                if len(job.reply) + data.size() <= MAX_REPLY:
                    job.reply.extend(bytes(data))
                else:
                    job.reply = None
                    process.kill()

        def complete(ok):
            if self._workers.get(key) is not job:
                return
            del self._workers[key]
            timeout.stop()
            receive()
            process.deleteLater()
            if not self._stopped and not job.cancelled and key in self._wanted:
                self.remember(key, self.decode(job.reply, request) if ok and job.reply is not None else None)
            self.fill_workers()

        process.started.connect(send)
        process.readyReadStandardOutput.connect(receive)
        process.finished.connect(lambda code, status: complete(code == 0 and status == QProcess.NormalExit))
        process.errorOccurred.connect(lambda error: complete(False) if error == QProcess.FailedToStart else None)
        timeout.timeout.connect(process.kill)
        timeout.start()
        process.start(sys.executable, ['-B', str(Path(__file__).with_name('preview_worker.py'))])

    @staticmethod
    def decode(reply, request):
        try:
            result = json.loads(reply)
            if (result.get('status') != 'ready' or result['source_identity'] != request['identity']
                    or result['target_identity'] != request['listed_target_identity']):
                return None
            width, height = result['render_width'], result['render_height']
            if not (1 <= width <= THUMBNAIL_EDGE and 1 <= height <= THUMBNAIL_EDGE):
                return None
            image = QImage.fromData(base64.b64decode(result['image'], validate=True), 'PNG')
            if image.width() == width and image.height() == height:
                return image
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
        return None

    def remember(self, key, image):
        with self._lock:
            if len(self._cache) == MAX_THUMBNAILS:
                expired = next(old for old in self._cache if old not in self._wanted)
                del self._cache[expired]
            self._cache[key] = image
        self._revision += 1
        self.changed.emit()

    def stop(self):
        self._stopped = True
        for job in self._workers.values():
            job.cancelled = True
        for job in tuple(self._workers.values()):
            job.process.kill()
            job.process.waitForFinished(100)
