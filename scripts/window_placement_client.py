"""Attach placement before showing a managed application window."""
import ctypes
from pathlib import Path

from PySide6.QtGui import QGuiApplication, QNativeInterface


class WindowPlacement:
    def __init__(self):
        self.manager = None
        native = QGuiApplication.instance().nativeInterface()
        if not isinstance(native, QNativeInterface.QWaylandApplication):
            return
        display = native.display()
        if not display:
            return
        library = Path(__file__).resolve().parents[1]/'.local/files-placement/libfiles-placement.so'
        self.library = ctypes.CDLL(str(library))
        self.library.files_placement_connect.argtypes = (ctypes.c_void_p,)
        self.library.files_placement_connect.restype = ctypes.c_void_p
        self.library.files_placement_tag.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p)
        self.library.files_placement_tag.restype = None
        self.library.files_placement_disconnect.argtypes = (ctypes.c_void_p,)
        self.library.files_placement_disconnect.restype = None
        self.manager = self.library.files_placement_connect(int(display))

    def tag(self, window, slot, identity):
        if not self.manager:
            return False
        window.create()
        surface = window.winId()
        if not surface:
            return False
        self.library.files_placement_tag(self.manager, surface, slot, identity.encode('ascii'))
        return True

    def close(self):
        if self.manager:
            self.library.files_placement_disconnect(self.manager)
            self.manager = None
