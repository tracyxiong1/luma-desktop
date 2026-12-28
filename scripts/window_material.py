"""Request title-bar regions on the Wayland surfaces owned by Qt."""
import ctypes
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QNativeInterface, QPlatformSurfaceEvent

ROOT = Path(__file__).resolve().parents[1]
CapabilityCallback = ctypes.CFUNCTYPE(None, ctypes.c_uint32)


@dataclass
class Surface:
    effect: int | None = None
    geometry: tuple | None = None
    retiring: bool = False


class WindowMaterial(QObject):
    changed = Signal()
    capability = Signal(bool)

    def __init__(self, app):
        super().__init__(app)
        self.surfaces = {}
        self.context = None
        self.available = False
        native = app.nativeInterface()
        if not isinstance(native, QNativeInterface.QWaylandApplication) or not native.display():
            return
        try:
            library = ctypes.CDLL(str(ROOT/'.local/files-placement/libfiles-placement.so'))
            signatures = {
                'connect': ((ctypes.c_void_p, CapabilityCallback), ctypes.c_void_p),
                'create': ((ctypes.c_void_p, ctypes.c_void_p), ctypes.c_void_p),
                'set_regions': ((ctypes.c_void_p, ctypes.c_void_p, *([ctypes.c_int]*8)), ctypes.c_int),
                'release': ((ctypes.c_void_p,), None),
                'disconnect': ((ctypes.c_void_p,), None),
            }
            for name, (arguments, result) in signatures.items():
                function = getattr(library, 'luma_titlebar_blur_'+name)
                function.argtypes, function.restype = arguments, result
                setattr(self, '_'+name, function)
        except (OSError, AttributeError):
            return
        self.library = library
        self.capability.connect(self._capability_changed, Qt.ConnectionType.QueuedConnection)
        self.notify = CapabilityCallback(lambda flags: self.capability.emit(bool(flags)))
        self.context = self._connect(int(native.display()), self.notify)
        app.aboutToQuit.connect(self.close)

    def _capability_changed(self, supported):
        if self.context and self.available != supported:
            self.available = supported
            self.changed.emit()

    def update(self, window, geometry, requested):
        if not self.context:
            return False
        entry = self.surfaces.get(window)
        if entry is None:
            if not requested:
                return False
            entry = self.surfaces[window] = Surface()
            window.installEventFilter(self)
            window.destroyed.connect(lambda _object=None, key=window: self._remove(key))
        if entry.retiring:
            return False
        enabled = requested and self.available and window.isVisible()
        if enabled and not entry.effect:
            surface = window.winId()
            if surface:
                entry.effect = self._create(self.context, surface)
        if not entry.effect:
            return False
        next_geometry = geometry if enabled else (0,) * 8
        if entry.geometry != next_geometry:
            if not self._set_regions(self.context, entry.effect, *next_geometry):
                self._set_regions(self.context, entry.effect, *((0,) * 8))
                entry.geometry = None
                return False
            entry.geometry = next_geometry
            # Qt owns wl_surface.commit. Request a redraw, and let Qt submit
            # both the new buffer and the pending region in that order.
            window.requestUpdate()
        return enabled

    def eventFilter(self, window, event):
        if event.type() != QEvent.Type.PlatformSurface:
            return False
        entry = self.surfaces.get(window)
        if entry is None:
            return False
        entry.retiring = event.surfaceEventType() == QPlatformSurfaceEvent.SurfaceEventType.SurfaceAboutToBeDestroyed
        if entry.retiring:
            self._release_effect(entry)
        self.changed.emit()
        return False

    def _release_effect(self, entry):
        if entry.effect:
            self._release(entry.effect)
            entry.effect, entry.geometry = None, None

    def _remove(self, window):
        entry = self.surfaces.pop(window, None)
        if entry:
            self._release_effect(entry)

    def close(self):
        if self.context:
            for entry in self.surfaces.values():
                self._release_effect(entry)
            self.surfaces.clear()
            self._disconnect(self.context)
            self.context, self.available = None, False


MenuCallback = ctypes.CFUNCTYPE(None, ctypes.c_uint32, ctypes.c_uint32)


class MenuDecorations(QObject):
    """Receive visual ownership on the Qt window's own Wayland connection."""
    received = Signal(int, bool)
    changed = Signal(QObject, bool)
    controlsReceived = Signal(int, int)
    controlsChanged = Signal(QObject, int)

    def __init__(self, app):
        super().__init__(app)
        self.context = None
        self.windows = {}
        self.offered = {}
        self.serial = 0
        native = app.nativeInterface()
        if not isinstance(native, QNativeInterface.QWaylandApplication) or not native.display():
            return
        try:
            library = ctypes.CDLL(str(ROOT/'.local/files-placement/libfiles-placement.so'))
            library.luma_menu_connect.argtypes = (ctypes.c_void_p, MenuCallback)
            library.luma_menu_connect.restype = ctypes.c_void_p
            library.luma_menu_watch.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)
            library.luma_menu_watch.restype = None
            library.luma_menu_disconnect.argtypes = (ctypes.c_void_p,)
            library.luma_menu_disconnect.restype = None
        except (OSError, AttributeError):
            return
        self.library = library
        self.received.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self.notify = MenuCallback(lambda cookie, value: self.received.emit(cookie, bool(value)))
        self.supports_controls = hasattr(library, 'luma_window_controls') and hasattr(library, 'luma_window_fullscreen')
        if self.supports_controls:
            arguments = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)
            library.luma_window_controls.argtypes = (*arguments, MenuCallback)
            library.luma_window_controls.restype = None
            library.luma_window_fullscreen.argtypes = arguments
            library.luma_window_fullscreen.restype = ctypes.c_int
            self.controlsReceived.connect(self._deliver_controls, Qt.ConnectionType.QueuedConnection)
            self.controls_callback = MenuCallback(self.controlsReceived.emit)
        self.context = library.luma_menu_connect(int(native.display()), self.notify)
        app.aboutToQuit.connect(self.close)

    def observe(self, window):
        if not self.context or window in self.windows:
            return
        self.windows[window] = None
        window.installEventFilter(self)
        window.destroyed.connect(lambda _object=None, key=window: self._remove(key))
        if window.isVisible():
            self._watch(window)

    def _watch(self, window):
        if self.windows.get(window) is None and (surface := window.winId()):
            self.serial += 1
            self.windows[window] = self.serial
            self.library.luma_menu_watch(self.context, surface, self.serial)
            if window in self.offered:
                self.library.luma_window_controls(self.context, surface, self.offered[window], self.controls_callback)

    def _remove(self, window):
        self.windows.pop(window, None)
        self.offered.pop(window, None)

    def set_controls(self, window, offered):
        if not self.context or not self.supports_controls or window not in self.windows:
            return
        self.offered[window] = offered
        if self.windows[window] and (surface := window.winId()):
            self.library.luma_window_controls(self.context, surface, offered, self.controls_callback)

    def fullscreen(self, window, enabled):
        if not self.context or not self.supports_controls or not self.windows.get(window):
            return False
        surface = window.winId()
        return bool(surface and self.library.luma_window_fullscreen(self.context, surface, enabled))

    def eventFilter(self, window, event):
        if self.context and window in self.windows:
            if event.type() == QEvent.Type.Show:
                self._watch(window)
            elif event.type() == QEvent.Type.PlatformSurface:
                if event.surfaceEventType() == QPlatformSurfaceEvent.SurfaceEventType.SurfaceAboutToBeDestroyed:
                    self.windows[window] = None
                    self.changed.emit(window, False)
                    self.controlsChanged.emit(window, -1)
        return False

    def _deliver(self, cookie, presented):
        # A recycled wl_surface or a queued event from a closed document must
        # never affect the next window, even when the QWindow was reused.
        for window, current in self.windows.items():
            if current == cookie:
                self.changed.emit(window, presented)
                return

    def _deliver_controls(self, cookie, available):
        for window, current in self.windows.items():
            if current == cookie:
                self.controlsChanged.emit(window, available)
                return

    def close(self):
        self.windows.clear()
        self.offered.clear()
        if self.context:
            self.library.luma_menu_disconnect(self.context)
            self.context = None
