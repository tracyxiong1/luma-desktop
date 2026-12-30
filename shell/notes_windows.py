"""Notes windows, with independent document checkpoints when a profile is active."""
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import uuid

from PySide6.QtCore import QEvent, QObject, Property, QSocketNotifier, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
import shiboken6

from note_document import NoteDocument
from profile_record import read_private_json, write_private_json
from window_placement_client import WindowPlacement


MAX_WINDOWS = 8
IDENTITY = re.compile('[0-9a-f]{32}')


class WindowList:
    def __init__(self, state_home):
        self.path = state_home/'notes-windows.json' if state_home else None
        self.error = ''
        self.windows = {1: ''}
        self.writable = True
        if self.path is None:
            return
        try:
            self.windows = self.load()
        except FileNotFoundError:
            pass  # A legacy profile has one independent notes-document.json.
        except (OSError, ValueError, RecursionError):
            self.writable = False
            self.error = 'The saved Notes windows could not be read. The original record was kept.'

    def load(self):
        value = read_private_json(self.path, 4096)
        if (not isinstance(value, dict) or set(value) != {'version', 'windows'}
                or type(value['version']) is not int or value['version'] != 1
                or not isinstance(value['windows'], list) or len(value['windows']) > MAX_WINDOWS):
            raise ValueError('Invalid Notes window list')
        windows = {}
        for entry in value['windows']:
            if not isinstance(entry, dict) or set(entry) != {'slot', 'identity'}:
                raise ValueError('Invalid Notes window entry')
            slot, identity = entry['slot'], entry['identity']
            if (type(slot) is not int or not 1 <= slot <= MAX_WINDOWS or slot in windows
                    or not isinstance(identity, str) or identity in windows.values()
                    or not ((slot == 1 and identity == '') or IDENTITY.fullmatch(identity))):
                raise ValueError('Invalid Notes window identity')
            windows[slot] = identity
        return windows

    def record_path(self, identity):
        if self.path is None:
            return None
        return self.path.with_name(f'notes-document.{identity}.json' if identity else 'notes-document.json')

    def save(self, windows):
        if self.path is None:
            self.windows = windows
            return True
        if not self.writable:
            return False
        if self.windows != windows or self.error:
            try:
                write_private_json(self.path, dict(version=1, windows=[dict(slot=slot, identity=identity)
                                                                      for slot, identity in windows.items()]))
            except OSError:
                self.error = 'The Notes window list could not be saved.'
                return False
            self.windows = windows
            self.error = ''
        return True


class NotesWindows(QObject):
    changed = Signal()

    def __init__(self, state_home, appearance, outputs, url, probe_factory):
        super().__init__()
        self.book = WindowList(state_home)
        self.appearance = appearance
        self.outputs = outputs
        self.url = QUrl.fromLocalFile(str(url))
        self.probe_factory = probe_factory
        self.opened = {}
        self.closing = set()
        self._close_key_window = None
        self._save_folder = None
        self.error = ''
        self.placement = None
        self.placement_error = ''
        self.context_socket = None
        if os.environ.get('LUMA_AGENT_DOCUMENTS') == '1' and os.environ.get('LUMA_APPLICATION_STATE_DIR'):
            self.listen_for_context(Path(os.environ['LUMA_APPLICATION_STATE_DIR']))
        if state_home is None:
            return
        try:
            self.placement = WindowPlacement()
        except (OSError, TypeError, AttributeError) as error:
            print(f'Could not initialize Notes window placement: {error}', file=sys.stderr)

    @Property(str, notify=changed)
    def message(self):
        return '\n'.join(filter(None, (self.error, self.book.error, self.placement_error)))

    @Property(bool, notify=changed)
    def canOpenWindow(self):
        return self.book.writable and len(self.book.windows.keys() | self.opened.keys()) < MAX_WINDOWS

    @Property(bool, notify=changed)
    def hasOtherWindows(self):
        return self.book.writable and any(slot not in self.opened for slot in self.book.windows)

    @Slot(str)
    def rememberSaveFolder(self, folder):
        # Shared by this session's windows, never persisted in a profile.
        try:
            self._save_folder = folder, os.stat(folder)
        except OSError:
            self._save_folder = None

    @Slot(str, result=str)
    def initialSaveFolder(self, current):
        def available(path, previous=None):
            try:
                info = os.stat(path)
                return (stat.S_ISDIR(info.st_mode) and (previous is None or os.path.samestat(info, previous))
                        and os.access(path, os.R_OK | os.W_OK | os.X_OK))
            except OSError:
                return False

        if self._save_folder:
            folder, previous = self._save_folder
            if available(folder, previous):
                return folder
            self._save_folder = None
            if current == folder:
                return str(Path.home())
        return current if available(current) else str(Path.home())

    def start(self, restore, *, document=None):
        if document is not None:
            if restore or self.book.path is not None:
                return False
            return self.open(1, '', restore=False, document=document)
        slots = tuple(self.book.windows)
        if not slots:
            return self.open(1, '', restore=False)
        return all(self.open(slot, self.book.windows[slot], restore=restore)
                   for slot in (slots if restore else slots[:1]))

    def eventFilter(self, window, event):
        # Closing on the Meta+W press can transfer focus before Wayland delivers
        # the release. Keep both halves on the original window, including when
        # Qt arms key repeat after dispatching the press.
        kind = event.type()
        if kind == QEvent.KeyPress:
            if event.isAutoRepeat():
                return window is self._close_key_window and event.key() == Qt.Key_W
            self._close_key_window = None
            if (event.key() == Qt.Key_W and event.modifiers() == Qt.MetaModifier
                    and window.isActive() and window.property('documentReady')):
                self._close_key_window = window
                return True
        elif window is self._close_key_window:
            if kind in (QEvent.FocusOut, QEvent.WindowDeactivate, QEvent.Hide, QEvent.Close,
                        QEvent.UngrabKeyboard, QEvent.MouseButtonPress, QEvent.TouchBegin):
                self._close_key_window = None
            elif kind == QEvent.KeyRelease and event.key() == Qt.Key_W and not event.isAutoRepeat():
                self._close_key_window = None
                if window.isActive() and window.property('documentReady'):
                    window.close()
                return True
        return False

    def open(self, slot, identity, *, restore, document=None):
        notes = NoteDocument(self.book.record_path(identity), restore=restore)
        if document is not None:
            notes.openNote(QUrl.fromLocalFile(document))
        probe = self.probe_factory(notes, slot)
        engine = QQmlApplicationEngine()
        engine.addImageProvider('note-print', notes.printPreview.provider())
        context = engine.rootContext()
        context.setContextProperty('theme', self.appearance)
        context.setContextProperty('noteDocument', notes)
        context.setContextProperty('notesWindows', self)
        context.setContextProperty('noteOutputs', self.outputs)
        context.setContextProperty('probe', probe)
        engine.load(self.url)
        roots = engine.rootObjects()
        if not roots or (slot not in self.book.windows and not self.book.save(self.book.windows | {slot: identity})):
            shiboken6.delete(engine)
            shiboken6.delete(probe)
            shiboken6.delete(notes)
            self.error = 'Could not open another Notes window.'
            self.changed.emit()
            return False
        self.opened[slot] = (engine, probe, notes)
        window = roots[0]
        window.installEventFilter(self)
        if self.book.path and (not self.placement or not self.placement.tag(window, slot, identity)):
            self.placement_error = 'Notes window positions could not be restored.'
        notes.start()
        self.outputs.show_fitted_window(window)
        self.error = ''
        self.changed.emit()
        return True

    @Slot()
    def newWindow(self):
        if self.canOpenWindow:
            slot = next(slot for slot in range(1, MAX_WINDOWS + 1)
                        if slot not in self.book.windows and slot not in self.opened)
            self.open(slot, uuid.uuid4().hex, restore=False)

    @Slot()
    def recoverWindows(self):
        for slot, identity in tuple(self.book.windows.items()):
            if slot not in self.opened:
                self.open(slot, identity, restore=True)

    @Slot(QObject, result=bool)
    def closeWindow(self, probe):
        slot = probe.window_slot
        if slot in self.closing:
            return True
        _, _, notes = self.opened[slot]
        identity = self.book.windows.get(slot)
        # A pending draft was never presented or discarded. Leave it available.
        if self.book.writable and not notes.pendingDraft and identity is not None:
            windows = dict(self.book.windows)
            del windows[slot]
            if not self.book.save(windows):
                if notes.dirty:
                    notes.checkpoint.start()
                self.changed.emit()
                return False
            if identity and notes.record:
                try:
                    notes.record.unlink(missing_ok=True)
                except OSError:
                    self.error = 'A closed Notes record could not be removed.'
        self.closing.add(slot)
        self.changed.emit()
        QTimer.singleShot(0, self, lambda: self.release(slot))
        return True

    def release(self, slot):
        engine, probe, notes = self.opened.pop(slot)
        notes.checkpoint.stop()
        shiboken6.delete(engine)
        shiboken6.delete(probe)
        shiboken6.delete(notes)
        self.closing.discard(slot)
        self.changed.emit()

    def listen_for_context(self, directory):
        from collaboration_files import endpoint
        from collaboration_notes import SOCKET_NAME
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_NONBLOCK)
        try:
            with endpoint(directory, SOCKET_NAME) as address:
                listener.bind(address)
                listener.listen(4)
        except OSError:
            listener.close()
            return
        self.context_path = directory/SOCKET_NAME
        self.context_socket = listener
        self.notifier = QSocketNotifier(listener.fileno(), QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self.send_context)

    def send_context(self):
        try:
            peer, _ = self.context_socket.accept()
            with peer:
                peer.setblocking(False)
                for slot, (engine, probe, notes) in self.opened.items():
                    if slot in self.closing or probe.note_target != 'editor' or not probe.focused:
                        continue
                    window = engine.rootObjects()[0]
                    if not window.isVisible() or window is not QGuiApplication.focusWindow():
                        continue
                    result = dict(width=window.width(), height=window.height(), slot=slot, name=notes.name,
                                  dirty=notes.dirty, text=probe.text[:8192], truncated=len(probe.text) > 8192)
                    peer.send(json.dumps(result, ensure_ascii=False).encode())
                    break
        except (OSError, UnicodeError):
            pass

    def dispose(self):
        if self.context_socket:
            self.notifier.setEnabled(False)
            self.context_socket.close()
            self.context_path.unlink(missing_ok=True)
        for slot in tuple(self.opened):
            self.release(slot)
        if self.placement:
            self.placement.close()
