"""Receive authorized Dock folder drops and window requests in Files."""
import ctypes
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QProcess, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication, QNativeInterface


ROOT = Path(__file__).resolve().parents[1]
FolderCallback = ctypes.CFUNCTYPE(None, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
Pointer = ctypes.c_void_p


class FolderDrop(QObject):
    received = Signal(int, object, object, int)

    def __init__(self, parent):
        super().__init__(parent)
        self.manager = None
        self.targets = {}
        self.workers = {}
        self.generation = 0
        native = QGuiApplication.instance().nativeInterface()
        if not os.environ.get('LUMA_APPLICATION_INSTANCE') or not isinstance(native, QNativeInterface.QWaylandApplication):
            return
        try:
            self.library = ctypes.CDLL(str(ROOT/'.local/files-placement/libfiles-placement.so'))
            for name, restype, argtypes in (
                ('connect', Pointer, (Pointer,)),
                ('target', Pointer, (Pointer, Pointer, ctypes.c_uint32, FolderCallback)),
                ('finished', None, (Pointer, ctypes.c_char_p, ctypes.c_uint32)),
                ('reuse_trash', ctypes.c_int, (Pointer, ctypes.c_char_p, Pointer)),
                ('set_trash_visible', None, (Pointer, ctypes.c_uint32)),
                ('release', None, (Pointer,)),
                ('disconnect', None, (Pointer,)),
            ):
                function = getattr(self.library, 'files_folder_'+name)
                function.restype, function.argtypes = restype, argtypes
            self.library.files_window_created.restype = None
            self.library.files_window_created.argtypes = (Pointer, ctypes.c_char_p, Pointer)
        except (OSError, AttributeError):
            return
        if display := native.display():
            self.manager = self.library.files_folder_connect(int(display))
        self.callback = FolderCallback(self.received.emit)
        self.received.connect(self.open, Qt.QueuedConnection)

    def register(self, browser):
        if not self.manager:
            return
        browser.window.create()
        if surface := browser.window.winId():
            self.generation += 1
            target = self.library.files_folder_target(self.manager, surface, self.generation, self.callback)
            if target:
                self.targets[self.generation] = (browser, target)
                if browser.window.property('showingTrash'):
                    self.library.files_folder_set_trash_visible(target, 1)

    def set_trash_visible(self, browser, visible):
        for owner, target in self.targets.values():
            if owner is browser:
                self.library.files_folder_set_trash_visible(target, int(visible))
                break

    def release(self, browser):
        key = next((key for key, (owner, _) in self.targets.items() if owner is browser), None)
        if key is not None:
            _, target = self.targets.pop(key)
            self.library.files_folder_release(target)
            if pending := self.workers.pop(key, None):
                pending.kill()

    def close(self):
        if self.manager:
            self.library.files_folder_disconnect(self.manager)
            self.manager = None

    def open(self, key, request, content, start_in_trash):
        entry = self.targets.get(key)
        if not entry:
            return
        browser, target = entry
        if content is None:
            self.parent().open_dock_window(browser, target, request, start_in_trash=bool(start_in_trash))
            return
        if key in self.workers or browser._closing:
            self.library.files_folder_finished(target, request, 0)
            return
        worker = QProcess(self)
        self.workers[key] = worker
        worker.setProgram(sys.executable)
        worker.setArguments([str(ROOT/'scripts/content_open_worker.py'), '--validate-folder'])
        worker.started.connect(lambda: (worker.write(content+b'\n'), worker.closeWriteChannel()))
        worker.finished.connect(lambda code, status: finish(code == 0 and status == QProcess.NormalExit))
        worker.errorOccurred.connect(lambda error: finish(False) if error == QProcess.FailedToStart else None)

        def finish(success):
            if self.workers.get(key) is worker:
                del self.workers[key]
                paths = None
                if success:
                    try:
                        paths = json.loads(bytes(worker.readAllStandardOutput())).get('paths')
                    except (ValueError, AttributeError):
                        pass
                opened = (isinstance(paths, list) and bool(paths) and all(isinstance(path, str) for path in paths)
                          and browser.open_tabs(paths))
                self.library.files_folder_finished(target, request, int(opened))
            worker.deleteLater()

        QTimer.singleShot(5000, worker, worker.kill)
        worker.start()
