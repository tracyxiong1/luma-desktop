"""Exercise actual Qt file notifications in both temporary and profiled Notes."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QUrl

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'shell'), str(ROOT/'scripts'), *sys.path]):
    from note_document import MAX_DOCUMENT_BYTES, NoteDocument, plain_text_bytes


class NoteDocumentTests(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QCoreApplication([])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder/'note.txt'

    def opened(self, *, profile=False, encoding='utf-8'):
        record = self.folder/'notes-document.json' if profile else None
        note = NoteDocument(record, restore=False)
        self.addCleanup(self.app.sendPostedEvents, note, QEvent.DeferredDelete)
        self.addCleanup(note.deleteLater)
        note.start()
        self.path.write_bytes(plain_text_bytes('初始', encoding))
        note.openNote(QUrl.fromLocalFile(str(self.path)))
        self.assertEqual(note.editor_text, '初始')
        self.assertFalse(note.externalChange)
        return note

    def wait_for(self, condition):
        deadline = time.monotonic() + 4
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition())

    def test_repeated_atomic_replacement_and_reload(self):
        note = self.opened(profile=True)
        for content in ('one', 'two', 'three'):
            peer = self.folder/'replacement'
            peer.write_text(content)
            peer.replace(self.path)
            self.wait_for(lambda: note.externalChange)
            self.assertEqual(note.diskPreview(), dict(text=content))
            note.reloadNote()
            self.assertEqual(note.editor_text, content)
            self.assertFalse(note.dirty or note.externalChange)

    def test_save_result_tracks_attempts_even_when_dirty_does_not_change(self):
        note = self.opened()
        self.assertIsNone(note.save_result)
        note.save(note.editor_text)
        self.assertEqual(note.save_result, dict(id=1, status='success', code='saved'))
        self.path.write_text('changed externally')
        note.save(note.editor_text)
        self.assertFalse(note.dirty)
        self.assertEqual(note.save_result, dict(id=2, status='error', code='save_conflict'))
        self.assertEqual(self.path.read_text(), 'changed externally')
        note.newNote()
        self.assertIsNone(note.save_result)
        note.save('draft', QUrl.fromLocalFile(str(self.folder/'missing'/'note.txt')))
        self.assertEqual(note.save_result, dict(id=3, status='error', code='save_failed'))
        note.save('draft', QUrl.fromLocalFile(str(self.folder/'copy.txt')))
        self.assertEqual(note.save_result, dict(id=4, status='success', code='saved'))
        self.assertEqual((self.folder/'copy.txt').read_text(), 'draft')

    def test_deletion_recreation_and_save_as_preserve_both_versions(self):
        note = self.opened(encoding='utf-16-le')
        note.edit('草稿')
        self.path.unlink()
        self.wait_for(lambda: note.externalChange and not note.watcher.files())
        note.save(note.editor_text)
        self.assertFalse(self.path.exists())
        self.path.write_text('new')
        self.wait_for(lambda: str(self.path) in note.watcher.files())
        self.assertEqual(note.diskPreview(), dict(text='new'))
        note.save(note.editor_text)
        self.assertTrue(note.dirty)
        copy = self.folder/'copy.txt'
        note.save(note.editor_text, QUrl.fromLocalFile(str(copy)))
        self.assertEqual(copy.read_bytes(), plain_text_bytes('草稿', 'utf-16-le'))
        self.assertEqual(self.path.read_text(), 'new')
        self.assertEqual(note.watcher.files(), [str(copy)])
        self.assertFalse(note.externalChange or note.dirty)
        self.assertCountEqual(self.folder.iterdir(), [self.path, copy])

    def test_unreadable_replacement_cannot_discard_or_overwrite_a_draft(self):
        note = self.opened()
        note.edit('draft')
        for invalid in (b'\xff\x81', b'a'*(MAX_DOCUMENT_BYTES + 1)):
            self.path.write_bytes(invalid)
            self.wait_for(lambda: note.externalChange)
            self.assertEqual(note.diskPreview(), {})
            note.reloadNote()
            self.assertTrue(note.error and note.dirty)
            self.assertEqual(note.editor_text, 'draft')
            note.save(note.editor_text)
            self.assertEqual(self.path.read_bytes(), invalid)
