"""Save plain text notes and recover them from a session profile."""
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF8
import hashlib
import os
from pathlib import Path
import re
import stat

from PySide6.QtCore import QFileSystemWatcher, QObject, Property, QIODevice, QSaveFile, QStandardPaths, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QTextDocument
from PySide6.QtQuick import QQuickTextDocument

from profile_record import read_private_json, write_private_json


MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_RECORD_BYTES = 6 * MAX_DOCUMENT_BYTES + 32 * 1024
MAX_SCROLL_Y = 100_000_000
RECOVERY_FILENAME = re.compile(r'notes-(?:windows|document(?:\.[0-9a-f]{32})?)\.json')
DIGEST = re.compile('[0-9a-f]{64}')
ENCODING_BOMS = {'utf-8': b'', 'utf-8-sig': BOM_UTF8, 'utf-16-le': BOM_UTF16_LE, 'utf-16-be': BOM_UTF16_BE}


class SaveConflict(ValueError):
    """The destination changed since this note was read."""


def document_state(path):
    return dict(version=1, document=os.fspath(path) if path is not None else None)


def text_digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def plain_text_bytes(text, encoding):
    if len(text) <= MAX_DOCUMENT_BYTES and '\0' not in text:
        data = ENCODING_BOMS[encoding] + text.encode(encoding.removesuffix('-sig'))
        if len(data) <= MAX_DOCUMENT_BYTES:
            return data
    raise ValueError('A note must be plain text up to 1 MiB.')


def read_note_state(path):
    try:
        value = read_private_json(path, MAX_RECORD_BYTES)
    except FileNotFoundError:
        return document_state(None)
    version = value.get('version') if isinstance(value, dict) else None
    fields = {'version', 'document'}
    encoded_draft_fields = fields | {'encoding', 'draft'}
    if (type(version) is not int or version not in (1, 2, 3, 4)
            or (version == 1 and set(value) != fields)
            or (version == 2 and set(value) != fields | {'draft'})
            or (version == 3 and set(value) not in (fields | {'view'}, fields | {'view', 'draft'}))
            or (version == 4 and set(value) not in (encoded_draft_fields, encoded_draft_fields | {'view'}))):
        raise ValueError('Invalid Notes record')
    document = value['document']
    if document is not None:
        if not isinstance(document, str) or not document.startswith('/') or '\0' in document:
            raise ValueError('Invalid saved document')
        os.fsencode(document)
    if 'draft' in value:
        draft = value['draft']
        if not isinstance(draft, dict) or set(draft) != {'text', 'base_sha256'} or not isinstance(draft['text'], str):
            raise ValueError('Invalid Notes draft')
        base = draft['base_sha256']
        if not isinstance(base, str) or not DIGEST.fullmatch(base):
            raise ValueError('Invalid Notes draft version')
        encoding = value.get('encoding', 'utf-8')
        if not isinstance(encoding, str) or encoding not in ENCODING_BOMS:
            raise ValueError('Invalid Notes draft encoding')
        plain_text_bytes(draft['text'], encoding)
    if 'view' in value:
        view = value['view']
        if (not isinstance(view, dict) or set(view) != {'anchor', 'cursor', 'scroll_y', 'text_sha256'}
                or not isinstance(view['text_sha256'], str) or not DIGEST.fullmatch(view['text_sha256'])
                or any(type(view[key]) is not int or not 0 <= view[key] <= MAX_DOCUMENT_BYTES
                       for key in ('anchor', 'cursor'))
                or type(view['scroll_y']) not in (int, float) or not 0 <= view['scroll_y'] <= MAX_SCROLL_Y):
            raise ValueError('Invalid Notes editor position')
    return value


def revision(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Choose a regular text file.')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def disk_revision(path, *, single_link=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if single_link and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError('Choose a regular file with no other links.')
    return revision(info)


def read_document(path):
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        version = revision(os.fstat(stream.fileno()))
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
        if version != revision(os.fstat(stream.fileno())):
            raise ValueError('The note changed while it was being read. Try opening it again.')
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError('Choose a plain text file up to 1 MiB.')
    encoding = next((name for name, bom in ENCODING_BOMS.items() if bom and data.startswith(bom)), 'utf-8')
    try:
        text = data[len(ENCODING_BOMS[encoding]):].decode(encoding.removesuffix('-sig'))
    except UnicodeError:
        raise ValueError('Choose a plain UTF-8 or BOM-marked UTF-16 text file.') from None
    if '\0' in text:
        raise ValueError('Choose a plain text file.')
    return text.replace('\r\n', '\n').replace('\r', '\n'), version, encoding


def file_path(url):
    path = Path(url.toLocalFile())
    if not url.isLocalFile() or not path.is_absolute():
        raise ValueError('Choose a local file.')
    return path


class NoteDocument(QObject):
    changed = Signal()
    replaceText = Signal(str, 'QVariantMap')
    saved = Signal()

    def __init__(self, record, *, restore):
        super().__init__()
        self.record = record
        self.path = self.version = None
        self._replace_candidate = None
        self._print_preview = None
        self.original_encoding = self.encoding = 'utf-8'
        self.original = self.editor_text = ''
        self.base_sha256 = text_digest('')
        self.editor_view = {}
        self.view_text = ''
        self.modified = self.conflict = self.reopened = self.ready = False
        self.save_sequence = 0
        self.save_result = None
        self.error = self.record_error = self.recovery_notice = ''
        self.saved_state = document_state(None)
        self.writable = True
        self.restore = restore
        self.checkpoint = QTimer(self, singleShot=True, interval=250)
        self.checkpoint.timeout.connect(self.write_checkpoint)
        self.disk_changed = self.pending = False
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self.checkDisk)
        self.retry_watch = QTimer(self, singleShot=True, interval=1500)
        self.retry_watch.timeout.connect(self.checkDisk)
        if record is None:
            return
        try:
            self.saved_state = read_note_state(record)
        except (OSError, ValueError, RecursionError):
            self.writable = False
            self.record_error = 'The saved Notes session could not be read. The original record was kept.'
        self.pending = not restore and bool(self.saved_state.get('draft'))
        if restore:
            self.restore_checkpoint()

    def restore_checkpoint(self):
        saved = self.saved_state['document']
        draft = self.saved_state.get('draft')
        if saved is not None:
            try:
                self.original, self.version, self.original_encoding = self.read_file(Path(saved))
                self.path = Path(saved)
                self.reopened = True
            except (OSError, ValueError):
                if not draft:
                    self.error = 'The previous note could not be reopened.'
        self.editor_text = self.original
        self.encoding = self.original_encoding
        self.base_sha256 = text_digest(self.original)
        if draft and (self.editor_text != draft['text'] or (saved is not None and self.version is None)):
            self.path = Path(saved) if saved is not None else None
            self.editor_text = draft['text']
            self.encoding = self.saved_state.get('encoding', 'utf-8')
            self.conflict = saved is not None and (self.version is None or self.base_sha256 != draft['base_sha256']
                                                   or self.original_encoding != self.encoding)
            self.base_sha256 = draft['base_sha256']
            self.modified = self.reopened = True
            self.recovery_notice = ('Recovered unsaved changes. The original file changed or is unavailable. Save a copy.'
                                    if self.conflict else 'Recovered unsaved changes.')
        view = self.saved_state.get('view')
        if view and view['text_sha256'] == text_digest(self.editor_text):
            self.editor_view = {key: view[key] for key in ('anchor', 'cursor', 'scroll_y')}
            self.view_text = self.editor_text

    @Property(str, constant=True)
    def initialText(self):
        return self.editor_text

    @Property(QObject, constant=True)
    def printPreview(self):
        if self._print_preview is None:
            from note_print import NotePrint
            self._print_preview = NotePrint(self)
        return self._print_preview

    @Property('QVariantMap', constant=True)
    def initialView(self):
        return self.editor_view

    @Property(str, notify=changed)
    def name(self):
        return self.path.name if self.path else 'Untitled'

    @Property(bool, notify=changed)
    def hasFile(self):
        return self.path is not None

    @Property(bool, notify=changed)
    def dirty(self):
        return self.modified

    @Property(bool, constant=True)
    def temporary(self):
        return self.record is None

    @Property(bool, notify=changed)
    def externalChange(self):
        return self.disk_changed or self.conflict

    @Slot()
    def checkDisk(self):
        # An atomic replacement (including our own QSaveFile commit)
        # invalidates the watch on the old inode. Re-arm it before stat.
        self.retry_watch.stop()
        for previous in self.watcher.files():
            if previous != str(self.path):
                self.watcher.removePath(previous)
        changed = False
        if self.path:
            name = str(self.path)
            if name not in self.watcher.files() and not self.watcher.addPath(name):
                self.retry_watch.start()
            try:
                changed = disk_revision(self.path) != self.version
            except (OSError, ValueError):
                changed = True
        if changed != self.disk_changed:
            self.disk_changed = changed
            self.changed.emit()

    @Slot(result='QVariantMap')
    def diskPreview(self):
        if self.path:
            try:
                return dict(text=self.read_file(self.path)[0])
            except (OSError, ValueError):
                pass
        return {}

    @Slot()
    def reloadNote(self):
        if self.path:
            self.openNote(QUrl.fromLocalFile(str(self.path)))

    @Property(bool, notify=changed)
    def pendingDraft(self):
        return self.pending

    @Property(str, notify=changed)
    def message(self):
        if self.pending:
            return '\n'.join(filter(None, ('A draft from the previous session is available.', self.record_error)))
        return '\n'.join(filter(None, (self.error, self.record_error, self.recovery_notice)))

    @Property(str, notify=changed)
    def folder(self):
        return str(self.path.parent if self.path else Path.home())

    @Property('QVariantList', constant=True)
    def places(self):
        places = []
        for label, location in (
                ('Home', QStandardPaths.HomeLocation), ('Desktop', QStandardPaths.DesktopLocation),
                ('Downloads', QStandardPaths.DownloadLocation), ('Documents', QStandardPaths.DocumentsLocation),
                ('Music', QStandardPaths.MusicLocation), ('Pictures', QStandardPaths.PicturesLocation),
                ('Movies', QStandardPaths.MoviesLocation)):
            path = QStandardPaths.writableLocation(location)
            if path and not any(p['path'] == path for p in places):
                places.append(dict(label=self.tr(label), icon=label, path=path))
        return places

    @Slot(str, bool, result='QVariantMap')
    def inspectFolder(self, location, create):
        self._replace_candidate = None
        path = Path(os.path.abspath(os.path.expanduser(location)))
        result = dict(path=str(path), parent=str(path.parent), url=QUrl.fromLocalFile(str(path)))
        try:
            if create:
                path.mkdir(exist_ok=True)
            if not stat.S_ISDIR(path.stat().st_mode):
                return dict(result, error=self.tr('Choose a folder, not a file.'))
            if not os.access(path, os.R_OK | os.X_OK):
                return dict(result, error=self.tr('You do not have permission to browse this folder.'))
        except FileNotFoundError:
            return dict(result, missing=not create, error=self.tr('Folder not found. Choose another location.'))
        except (OSError, ValueError):
            return dict(result, error=self.tr('Cannot access this folder. Check the location and permissions.'))
        return result

    @Slot(str, str, result='QVariantMap')
    def createFolder(self, directory, name):
        self._replace_candidate = None
        parent = Path(directory)
        if not parent.is_absolute() or '..' in parent.parts or '\0' in directory:
            return dict(error=self.tr('Cannot access this folder. Check the location and permissions.'))
        if not name.strip() or name in ('.', '..') or '/' in name or '\0' in name:
            return dict(error=self.tr('Enter a folder name without a slash.'))
        path = parent / name
        try:
            path.mkdir()
        except FileExistsError:
            return dict(error=self.tr('A file or folder with that name already exists.'))
        except FileNotFoundError:
            return dict(error=self.tr('Folder not found. Choose another location.'))
        except (OSError, UnicodeError):
            return dict(error=self.tr('Could not create the folder. Check permissions and available space.'))
        result = self.inspectFolder(str(path), False)
        return dict(error=result['error']) if 'error' in result else result

    @Slot()
    def cancelReplace(self):
        self._replace_candidate = None

    @Slot(str, str, str, bool, result='QVariantMap')
    def saveAs(self, text, directory, name, replace):
        return self._submit(directory, name, replace, text=text)

    @Slot(str, str, bool, result='QVariantMap')
    def exportPdf(self, directory, name, replace):
        return self._submit(directory, name, replace, preview=self.printPreview)

    def _pdf_destination(self, path):
        self.check_document_path(path)
        # Never replace a hard link, including aliases of private session
        # records. Protect both the opened inode and its name after a move.
        before = disk_revision(path, single_link=True)
        if self.path is not None and (
                os.path.realpath(path) == os.path.realpath(self.path)
                or (before and self.version and before[:2] == self.version[:2])):
            raise ValueError('Choose a different name to keep the original note.')
        parent = path.parent.stat()
        return before, (parent.st_dev, parent.st_ino)

    def _submit(self, directory, name, replace, *, text='', preview=None):
        # The submitted target is always the pair shown in the picker. A folder
        # selection, a previous attempt or a focus change cannot supply the name.
        def failure(message, code='invalid_note', **fields):
            if preview is None:
                self._finish_save(code)
            return dict(error=message, **fields)

        confirmed, self._replace_candidate = self._replace_candidate, None
        if not Path(directory).is_absolute() or '..' in Path(directory).parts or '\0' in directory:
            return failure(self.tr('Cannot access this folder. Check the location and permissions.'))
        if not name.strip() or name in ('.', '..') or '/' in name or '\0' in name:
            return failure(self.tr('Enter a file name without a slash.'))
        path = Path(directory) / name
        try:
            generation = folder_id = None
            if preview is None:
                before = disk_revision(path)
            else:
                if path.suffix.lower() != '.pdf' or not path.stem.strip():
                    raise ValueError('Use a file name ending in .pdf.')
                generation = preview.generation
                if self.pending or not generation or not preview.matches(self.editor_text):
                    raise ValueError('Reopen the print preview and try again.')
                before, folder_id = self._pdf_destination(path)
            candidate = path, before, folder_id, generation
            if replace and candidate != confirmed:
                # A cancelled prompt or a PDF decision is not a document save.
                if preview is None and confirmed and confirmed[0] == path and confirmed[3] is None:
                    self._finish_save('save_conflict')
                return dict(error=self.tr('The destination changed. Check it and save again.'))
            if before is not None and not replace:
                self._replace_candidate = candidate
                return dict(confirm=True)
            if preview is None:
                self.save_to(path, text, expected=before)
                self._finish_save('saved')
            else:
                data = preview.pdf_bytes()
                if not isinstance(data, bytes) or not data.startswith(b'%PDF-'):
                    raise ValueError('Could not create the PDF. Try again.')
                if generation != preview.generation or not preview.matches(self.editor_text):
                    raise ValueError('Reopen the print preview and try again.')
                self._write_bytes(path, data, before, pdf_folder=folder_id)
        except OSError:
            # QSaveFile may only report a generic open failure when a directory
            # disappears after the picker was opened.
            folder = self.inspectFolder(directory, False)
            if 'error' in folder:
                return failure(folder['error'], 'save_failed', refresh=True)
            return failure(self.tr('Could not write the file. Check permissions and available space.'), 'save_failed')
        except ValueError as error:
            return failure(self.tr(str(error)), 'save_conflict' if isinstance(error, SaveConflict) else 'invalid_note')
        return dict(saved=True)

    def remember(self, state):
        if self.record is None:
            return True
        if not self.writable:
            return False
        if state == self.saved_state:
            self.record_error = ''
            return True
        try:
            write_private_json(self.record, state)
        except OSError:
            self.record_error = 'The Notes recovery state could not be saved.'
            return False
        self.saved_state = state
        self.record_error = ''
        return True

    def start(self):
        self.ready = True
        self.checkDisk()
        if self.restore and not self.modified and self.saved_state.get('draft'):
            self.write_checkpoint()
        elif not self.restore and not self.saved_state.get('draft'):
            self.remember(document_state(None))
        self.changed.emit()

    def write_checkpoint(self):
        if self.record is None:
            self.changed.emit()
            return
        state = document_state(self.path)
        if self.modified:
            try:
                plain_text_bytes(self.editor_text, self.encoding)
            except ValueError:
                self.record_error = 'These changes exceed the Notes recovery limit. Earlier recovery data was kept.'
                self.changed.emit()
                return
            state.update(version=2, draft=dict(text=self.editor_text, base_sha256=self.base_sha256))
        if self.editor_view and self.view_text == self.editor_text and (self.path is not None or self.modified):
            digest = text_digest(self.editor_text) if self.modified else self.base_sha256
            state.update(version=3, view=dict(self.editor_view, text_sha256=digest))
        if self.modified and self.encoding != 'utf-8':
            state.update(version=4, encoding=self.encoding)
        self.remember(state)
        self.changed.emit()

    def remove_checkpoint(self, path):
        if not self.remember(document_state(path)) and self.saved_state.get('draft'):
            self.changed.emit()
            return False
        self.checkpoint.stop()
        return True

    @Slot(result=bool)
    def discardForClose(self):
        return self.remove_checkpoint(self.path)

    @Slot()
    def recoverDraft(self):
        if self.pending:
            self.pending = False
            self.restore_checkpoint()
            self.checkDisk()
            if not self.modified:
                self.write_checkpoint()
            self.replaceText.emit(self.editor_text, self.editor_view)
            self.changed.emit()

    @Slot()
    def discardPendingDraft(self):
        if self.pending and self.remove_checkpoint(None):
            self.pending = False
            self.changed.emit()

    def select(self, path, text, version, encoding='utf-8'):
        if not self.remove_checkpoint(path):
            return
        self.save_result = None
        self.path, self.version = path, version
        self.original_encoding = self.encoding = encoding
        self.original = self.editor_text = text
        self.editor_view, self.view_text = {}, text
        self.base_sha256 = text_digest(text)
        self.modified = self.conflict = False
        self.error = self.recovery_notice = ''
        self.checkDisk()
        self.replaceText.emit(text, {})
        self.changed.emit()

    @Slot()
    def newNote(self):
        self.select(None, '', None)

    @Slot(QUrl)
    def openNote(self, url):
        try:
            path = file_path(url)
            text, version, encoding = self.read_file(path)
        except OSError:
            self.error = 'The note could not be opened.'
        except ValueError as error:
            self.error = str(error)
        else:
            self.select(path, text, version, encoding)
            return
        self.changed.emit()

    @Slot(str)
    def edit(self, text):
        if not self.ready or self.pending or text == self.editor_text:
            return
        previously_dirty = self.modified
        self.editor_text = text
        self.modified = text != self.original or (self.conflict and self.version is None)
        if not self.modified:
            self.conflict = False
            self.encoding = self.original_encoding
            self.base_sha256 = text_digest(self.original)
            self.recovery_notice = ''
            self.checkpoint.stop()
            self.write_checkpoint()
            return
        if self.record and not self.checkpoint.isActive():
            self.checkpoint.start()
        if self.modified != previously_dirty:
            self.changed.emit()

    @Slot(QObject, str, result='QVariantList')
    def findStarts(self, editor, query):
        """Bound the live counter, using the same Qt matching and UTF-16 offsets as Find Next."""
        if not query or not isinstance(editor, QQuickTextDocument):
            return []
        document = editor.textDocument()
        starts = []
        position = 0
        while len(starts) < 100:
            cursor = document.find(query, position)
            if cursor.isNull() or cursor.selectionEnd() <= position:
                break
            starts.append(cursor.selectionStart())
            position = cursor.selectionEnd()
        return starts

    @Slot(QObject, str, int, bool, result='QVariantMap')
    def findText(self, editor, query, position, backwards):
        if not query or not isinstance(editor, QQuickTextDocument):
            return {}
        document = editor.textDocument()
        end = document.characterCount() - 1
        flags = QTextDocument.FindFlag.FindBackward if backwards else QTextDocument.FindFlag(0)
        cursor = document.find(query, min(max(position, 0), end), flags)
        if cursor.isNull():
            cursor = document.find(query, end if backwards else 0, flags)
        return {} if cursor.isNull() else dict(start=cursor.selectionStart(), end=cursor.selectionEnd())

    @Slot(QObject, str, int, int, str, result=int)
    def replaceMatch(self, editor, query, start, end, replacement):
        """Recheck the selected literal and replace it as one undoable Qt edit."""
        if self.pending or not query or not isinstance(editor, QQuickTextDocument):
            return -1
        cursor = editor.textDocument().find(query, start)
        if cursor.isNull() or cursor.selectionStart() != start or cursor.selectionEnd() != end:
            return -1
        cursor.insertText(replacement)
        return cursor.position()

    @Slot(int, int, float)
    def recordView(self, anchor, cursor, scroll_y):
        if (not self.ready or self.pending or not 0 <= scroll_y <= MAX_SCROLL_Y
                or not 0 <= anchor <= MAX_DOCUMENT_BYTES or not 0 <= cursor <= MAX_DOCUMENT_BYTES):
            return
        scroll_y = round(scroll_y, 2)
        view = dict(anchor=anchor, cursor=cursor, scroll_y=scroll_y) if anchor or cursor or scroll_y else {}
        if view != self.editor_view or self.view_text != self.editor_text:
            self.editor_view, self.view_text = view, self.editor_text
            if self.record and (self.path is not None or self.modified) and not self.checkpoint.isActive():
                self.checkpoint.start()

    def _write_bytes(self, path, data, before, *, pdf_folder=None):
        def check_target():
            if pdf_folder is not None:
                unchanged = self._pdf_destination(path) == (before, pdf_folder)
            else:
                unchanged = disk_revision(path) == before
            if not unchanged:
                raise SaveConflict('The destination changed. Check it and save again.')

        check_target()
        target = QSaveFile(str(path))
        if not target.open(QIODevice.OpenModeFlag.WriteOnly):
            if (before is not None and disk_revision(path) == before
                    and os.access(path, os.R_OK, effective_ids=True)
                    and not os.access(path, os.W_OK, effective_ids=True)):
                raise ValueError(self.tr('This file is read-only. Use Save As to keep your changes.'))
            raise OSError(target.errorString())
        try:
            if target.write(data) != len(data):
                raise OSError(target.errorString())
            check_target()
        except (OSError, ValueError):
            target.cancelWriting()
            raise
        if not target.commit():
            raise OSError(target.errorString())

    def save_to(self, path, text, *, expected=...):
        self.check_document_path(path)
        data = plain_text_bytes(text, self.encoding)
        before = disk_revision(path)
        if expected is not ... and before != expected:
            raise SaveConflict('The destination changed. Check it and save again.')
        if self.path is not None and (self.conflict or before != self.version):
            # Save As may reach the original through a folder symlink. Compare
            # locations even after an external editor has replaced the inode.
            if path == self.path or os.path.realpath(path) == os.path.realpath(self.path):
                raise SaveConflict('The note changed on disk. Reopen it or save a copy.')
        if self.checkpoint.isActive():
            self.checkpoint.stop()
            self.write_checkpoint()
        self._write_bytes(path, data, before)
        self.path, self.version = path, disk_revision(path)
        self.original_encoding = self.encoding
        self.original = self.editor_text = text
        self.base_sha256 = text_digest(text)
        self.modified = self.conflict = False
        self.error = self.recovery_notice = ''
        self.checkDisk()
        self.checkpoint.stop()
        self.write_checkpoint()
        self.saved.emit()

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
            code = 'save_failed'
        except ValueError as error:
            self.error = str(error)
            code = 'save_conflict' if isinstance(error, SaveConflict) else 'invalid_note'
        else:
            code = 'saved'
        self._finish_save(code)

    def _finish_save(self, code):
        self.save_sequence += 1
        self.save_result = dict(id=self.save_sequence, status='success' if code == 'saved' else 'error', code=code)
        self.changed.emit()

    def check_document_path(self, path):
        if self.record and RECOVERY_FILENAME.fullmatch(path.name) and path.parent.samefile(self.record.parent):
            raise ValueError('Choose a document outside the Notes recovery records.')

    def read_file(self, path):
        self.check_document_path(path)
        return read_document(path)
