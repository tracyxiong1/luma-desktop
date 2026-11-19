"""Explicit UTF-8 note saves and opt-in reopening from a session profile."""
import os
from pathlib import Path
import stat

from PySide6.QtCore import QObject, Property, QIODevice, QSaveFile, QUrl, Signal, Slot

from profile_record import read_private_json, write_private_json


MAX_DOCUMENT_BYTES = 1024 * 1024


def revision(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Choose a regular text file.')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def disk_revision(path):
    try:
        return revision(path.lstat())
    except FileNotFoundError:
        return None


def read_document(path):
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        version = revision(os.fstat(stream.fileno()))
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
        if version != revision(os.fstat(stream.fileno())):
            raise ValueError('The note changed while it was being read. Try opening it again.')
    if len(data) > MAX_DOCUMENT_BYTES or b'\0' in data:
        raise ValueError('Choose a plain UTF-8 text file up to 1 MiB.')
    try:
        text = data.decode('utf-8')
    except UnicodeError:
        raise ValueError('Choose a plain UTF-8 text file.') from None
    return text.replace('\r\n', '\n').replace('\r', '\n'), version


def file_path(url):
    path = Path(url.toLocalFile())
    if not url.isLocalFile() or not path.is_absolute():
        raise ValueError('Choose a local file.')
    return path


class NoteDocument(QObject):
    changed = Signal()
    replaceText = Signal(str)

    def __init__(self, record, *, restore):
        super().__init__()
        self.record = record
        self.path = self.version = self.saved_path = None
        self.original = ''
        self.modified = False
        self.error = self.record_error = ''
        self.writable = True
        self.reopened = False
        self.restore = restore
        try:
            value = read_private_json(record, 32 * 1024)
            if (not isinstance(value, dict) or set(value) != {'version', 'document'}
                    or type(value['version']) is not int or value['version'] != 1):
                raise ValueError('Invalid Notes record')
            saved = value['document']
            if saved is not None:
                if not isinstance(saved, str) or not saved.startswith('/') or '\0' in saved:
                    raise ValueError('Invalid saved document')
                os.fsencode(saved)
                self.saved_path = Path(saved)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            self.writable = False
            self.record_error = 'The saved Notes session could not be read. The original record was kept.'
        if restore and self.saved_path is not None:
            try:
                self.original, self.version = read_document(self.saved_path)
                self.path = self.saved_path
                self.reopened = True
            except (OSError, ValueError):
                self.error = 'The previous note could not be reopened.'

    @Property(str, constant=True)
    def initialText(self):
        return self.original

    @Property(str, notify=changed)
    def name(self):
        return self.path.name if self.path else 'Untitled'

    @Property(bool, notify=changed)
    def hasFile(self):
        return self.path is not None

    @Property(bool, notify=changed)
    def dirty(self):
        return self.modified

    @Property(str, notify=changed)
    def message(self):
        return '\n'.join(filter(None, (self.error, self.record_error)))

    @Property(QUrl, notify=changed)
    def folder(self):
        return QUrl.fromLocalFile(str(self.path.parent if self.path else Path.home()))

    def remember(self, path):
        if not self.writable or path == self.saved_path:
            return
        try:
            write_private_json(self.record, dict(version=1, document=str(path) if path else None))
        except OSError:
            self.record_error = 'The Notes session location could not be saved.'
        else:
            self.saved_path = path
            self.record_error = ''

    def start(self):
        if not self.restore:
            self.remember(None)
            self.changed.emit()

    def select(self, path, text, version):
        self.path, self.original, self.version = path, text, version
        self.modified = False
        self.error = ''
        self.remember(path)
        self.replaceText.emit(text)
        self.changed.emit()

    @Slot()
    def newNote(self):
        self.select(None, '', None)

    @Slot(QUrl)
    def openNote(self, url):
        try:
            path = file_path(url)
            text, version = read_document(path)
        except OSError:
            self.error = 'The note could not be opened.'
        except ValueError as error:
            self.error = str(error)
        else:
            self.select(path, text, version)
            return
        self.changed.emit()

    @Slot(str)
    def edit(self, text):
        dirty = text != self.original
        if dirty != self.modified:
            self.modified = dirty
            self.changed.emit()

    def save_to(self, path, text):
        data = text.encode('utf-8')
        if len(data) > MAX_DOCUMENT_BYTES or b'\0' in data:
            raise ValueError('A note must be plain UTF-8 text up to 1 MiB.')
        before = disk_revision(path)
        if path == self.path and before != self.version:
            raise ValueError('The note changed on disk. Reopen it or save a copy.')
        target = QSaveFile(str(path))
        if not target.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(target.errorString())
        if target.write(data) != len(data) or disk_revision(path) != before:
            target.cancelWriting()
            raise OSError('The destination changed or the write failed.')
        if not target.commit():
            raise OSError(target.errorString())
        self.path, self.version, self.original = path, disk_revision(path), text
        self.modified = False
        self.remember(path)
        self.error = ''

    @Slot(str)
    @Slot(str, QUrl)
    def save(self, text, url=None):
        try:
            path = file_path(url) if url is not None else self.path
            if path is None:
                raise ValueError('Choose where to save the note.')
            self.save_to(path, text)
        except OSError:
            self.error = 'The note could not be saved.'
        except ValueError as error:
            self.error = str(error)
        self.changed.emit()
