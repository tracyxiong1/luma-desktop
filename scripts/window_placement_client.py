"""Window placement and foreign parents on Qt's owning Wayland connection."""
import ctypes
from pathlib import Path

from PySide6.QtGui import QGuiApplication, QNativeInterface


LIBRARY = Path(__file__).resolve().parents[1]/'.local/files-placement/libfiles-placement.so'


def wayland_display():
    native = QGuiApplication.instance().nativeInterface()
    return native.display() if isinstance(native, QNativeInterface.QWaylandApplication) else None


class ForeignParent:
    def __init__(self, identifier):
        self.handle = None
        protocol, _, token = identifier.partition(':')
        if protocol != 'wayland' or not token:
            return
        display = wayland_display()
        if not display:
            return
        self.library = ctypes.CDLL(str(LIBRARY))
        self.library.files_foreign_parent_import.argtypes = (ctypes.c_void_p, ctypes.c_char_p)
        self.library.files_foreign_parent_import.restype = ctypes.c_void_p
        self.library.files_foreign_parent_attach.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        self.library.files_foreign_parent_attach.restype = None
        self.library.files_foreign_parent_release.argtypes = (ctypes.c_void_p,)
        self.library.files_foreign_parent_release.restype = None
        self.handle = self.library.files_foreign_parent_import(int(display), token.encode('utf-8'))

    def attach(self, window):
        if self.handle and (surface := window.winId()):
            self.library.files_foreign_parent_attach(self.handle, surface)

    def close(self):
        if self.handle:
            self.library.files_foreign_parent_release(self.handle)
            self.handle = None


class WindowPlacement:
    def __init__(self):
        self.manager = None
        display = wayland_display()
        if not display:
            return
        self.library = ctypes.CDLL(str(LIBRARY))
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
