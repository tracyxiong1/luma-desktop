"""Expose only the immutable receipt carried by the current native input event.

The launcher validates the pinned Qt build. This bridge attaches to the already
loaded WaylandClient library, never loads another copy or substitutes a recent
receipt. Its lifetime is the Shell QApplication/process; hot detach is not a
supported product operation.
"""
import ctypes
import os
import sys

from PySide6.QtCore import QEvent, QThread, Qt
from PySide6.QtGui import QGuiApplication
import shiboken6


class InputReceipts:
    def __init__(self, application):
        if QGuiApplication.instance() is not application or QThread.currentThread() != application.thread():
            raise RuntimeError('Shell input bridge must be installed on the application thread')
        if os.environ.get('LUMA_SHELL_INPUT_RECEIPTS') != '1':
            raise RuntimeError('Shell input receipts must be enabled before constructing Qt')
        # RTLD_NOLOAD prevents loading a second WaylandClient with different
        # private Qt types. A missing library or C ABI is a startup failure.
        self.library = ctypes.CDLL('libQt6WaylandClient.so.6', mode=os.RTLD_NOLOAD | ctypes.RTLD_LOCAL)
        from qt_runtime import load_gui_notify
        self._notify, self._register_root = load_gui_notify()
        signatures = {
            'luma_input_install': ([], ctypes.c_bool),
            'luma_input_begin_notify': ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_uint64),
            'luma_input_end_notify': ([ctypes.c_uint64], ctypes.c_bool),
            'luma_input_current_receipt': ([], ctypes.c_uint64),
            'luma_input_disabled': ([], ctypes.c_bool),
            'luma_popup_capture_input_v1': ([], ctypes.c_uint64),
            'luma_popup_capture_trigger_v1': ([ctypes.c_uint64], ctypes.c_uint32),
            'luma_popup_begin_input_v1': ([ctypes.c_void_p, ctypes.c_uint32,
                                         ctypes.c_uint64, ctypes.c_uint64], ctypes.c_uint64),
            'luma_popup_begin_accessible_v1': ([ctypes.c_void_p, ctypes.c_uint64,
                                              ctypes.c_uint64], ctypes.c_uint64),
            'luma_popup_bind_window_v1': ([ctypes.c_void_p, ctypes.c_uint64, ctypes.c_void_p], ctypes.c_bool),
            'luma_popup_context_v1': ([ctypes.c_void_p, ctypes.c_uint64], ctypes.c_uint64),
            'luma_popup_cancel_v1': ([ctypes.c_uint64], ctypes.c_bool),
            'luma_popup_release_capture_v1': ([ctypes.c_uint64], None),
            'luma_dock_entry_observe_v1': ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_bool),
            'luma_dock_entry_unobserve_v1': ([ctypes.c_void_p], ctypes.c_bool),
            'luma_dock_entry_consume_v1': ([ctypes.c_void_p, ctypes.c_uint64,
                                           ctypes.POINTER(ctypes.c_uint64),
                                           ctypes.POINTER(ctypes.c_uint64)], ctypes.c_bool),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.library, name)
            function.argtypes, function.restype = arguments, result
        self.application = application
        self.failed = False
        if not self.library.luma_input_install():
            raise RuntimeError('Cannot install the pinned Shell input receipt bridge')

    def install_application_root(self):
        if not self._register_root(shiboken6.getCppPointer(self.application)[0]):
            raise RuntimeError('Cannot register the Shell accessible application root')

    def deliver(self, receiver, event):
        # CDLL drops the GIL while Qt may synchronously wait for its QML loader.
        # Dispatch through the qualified native base, never the Python override.
        return self._notify(
            shiboken6.getCppPointer(self.application)[0],
            shiboken6.getCppPointer(receiver)[0], shiboken6.getCppPointer(event)[0])

    def begin(self, receiver, event):
        return self.library.luma_input_begin_notify(
            shiboken6.getCppPointer(receiver)[0], shiboken6.getCppPointer(event)[0])

    def end(self, token):
        return self.library.luma_input_end_notify(token)

    def capture(self):
        if self.failed:
            return ''
        value = self.library.luma_input_current_receipt()
        return str(value) if value else ''

    def observe_dock_entry(self, root, receiver):
        return (not self.failed and self.library.luma_dock_entry_observe_v1(
            shiboken6.getCppPointer(root)[0], shiboken6.getCppPointer(receiver)[0]))

    def unobserve_dock_entry(self, receiver):
        return self.library.luma_dock_entry_unobserve_v1(shiboken6.getCppPointer(receiver)[0])

    def consume_dock_entry(self, root, notice):
        # The callback's original integer is an immutable notification handle,
        # not an input receipt or a request for the current/latest entry.
        if self.failed or type(notice) is not int or not 0 < notice <= (1 << 64) - 1:
            return None
        shell_generation, entry_generation = ctypes.c_uint64(), ctypes.c_uint64()
        if not self.library.luma_dock_entry_consume_v1(
                shiboken6.getCppPointer(root)[0], notice,
                ctypes.byref(shell_generation), ctypes.byref(entry_generation)):
            return None
        if not shell_generation.value or not entry_generation.value:
            return None
        return str(shell_generation.value), entry_generation.value

    def fail(self):
        if not self.failed:
            self.failed = True
            # Zero-token misuse disables the native bridge too. Never continue
            # with an outer receipt after a Python/native scope mismatch.
            self.library.luma_input_end_notify(0)
            print('Shell input receipt scope failed; restarting the Shell', file=sys.stderr, flush=True)
            self.application.exit(1)


class ReceiptApplication(QGuiApplication):
    def __init__(self, arguments):
        self._input_receipts = None
        super().__init__(arguments)

    def install_input_receipts(self, *, shell_root=False):
        """Call after the complete QApplication constructor has returned."""
        if self._input_receipts is not None:
            raise RuntimeError('Shell input bridge is already installed')
        self._input_receipts = InputReceipts(self)
        if shell_root:
            self._input_receipts.install_application_root()

    def input_receipt(self):
        return self._input_receipts.capture() if self._input_receipts else ''

    def input_receipts_failed(self):
        return self._input_receipts is None or self._input_receipts.failed

    def popup_input_bridge(self):
        return self._input_receipts

    def notify(self, receiver, event):
        bridge = self._input_receipts
        if bridge is None:
            return super().notify(receiver, event)
        if QThread.currentThread() != self.thread():
            return bridge.deliver(receiver, event)
        if receiver is self and event.type() == QEvent.OrientationChange:
            popup = self.focusWindow()
            root = popup.transientParent() if popup and popup.type() == Qt.Popup else None
            if root is not None and root.property('_luma_dock_root_identity'):
                # Qt also emits this event for an aspect ratio change and
                # would close every popup. Core owns the Dock grab and retires
                # it if the layout or a held input can no longer be reused.
                return False
        try:
            token = bridge.begin(receiver, event)
        except Exception:
            bridge.fail()
            return False
        if not token:
            bridge.fail()
            return False
        try:
            return bridge.deliver(receiver, event)
        finally:
            try:
                ended = bridge.end(token)
            except Exception:
                ended = False
            if not ended:
                bridge.fail()
