"""Exercise the Notes save boundary with a deterministic in-memory renderer."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSaveFile, QUrl

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'shell'), str(ROOT/'scripts'), *sys.path]):
    from note_document import NoteDocument, plain_text_bytes


class Preview(QObject):
    payload = b'%PDF-1.6\nfixture\n%%EOF\n'

    def __init__(self, parent):
        super().__init__(parent)
        self.generation = 'first'
        self.text = parent.editor_text
        self.renders = 0

    def matches(self, text):
        return self.text == text

    def pdf_bytes(self):
        self.renders += 1
        return self.payload


class NotePdfTests(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QCoreApplication([])
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(sys.modules, note_print=SimpleNamespace(NotePrint=Preview)))
        self.source = self.folder/'Draft.pdf'  # A plain text document can have any extension.
        self.source.write_bytes(plain_text_bytes('初始', 'utf-16-be'))
        self.target = self.folder/'计划.PdF'
        note = self.note = self.document(self.folder/'notes-document.json')
        note.openNote(QUrl.fromLocalFile(str(self.source)))
        note.edit('Unsaved 草稿')
        note.recordView(1, 4, 2.5)
        self.signals = []
        note.replaceText.connect(lambda *_: self.signals.append('replace'))
        note.saved.connect(lambda: self.signals.append('save'))
        note.changed.connect(lambda: self.signals.append('change'))
        self.initial = self.snapshot()

    def document(self, record):
        note = NoteDocument(record, restore=False)
        self.addCleanup(self.app.sendPostedEvents, note, QEvent.DeferredDelete)
        self.addCleanup(note.deleteLater)
        note.start()
        return note

    def snapshot(self):
        note = self.note
        return (note.path, note.version, note.original, note.editor_text, note.dirty, note.externalChange,
                note.encoding, note.original_encoding, note.base_sha256, dict(note.editor_view), note.message,
                note.checkpoint.isActive(), note.watcher.files(), note.record.read_bytes(), self.source.read_bytes())

    def export(self, *, replace=False):
        return self.note.exportPdf(str(self.folder), self.target.name, replace)

    def assert_unchanged(self):
        self.assertEqual(self.snapshot(), self.initial)
        self.assertFalse(self.signals)

    def test_create_and_replace_do_not_save_the_note(self):
        preview = self.note.printPreview
        self.assertIs(preview, self.note.printPreview)
        self.assertEqual(self.export(), dict(saved=True))
        self.assertEqual(self.target.read_bytes(), Preview.payload)
        self.target.write_bytes(b'old')
        previous = self.target.stat().st_ino
        self.assertEqual(self.export(), dict(confirm=True))
        self.assertEqual(preview.renders, 1)
        self.assertEqual(self.export(replace=True), dict(saved=True))
        self.assertNotEqual(self.target.stat().st_ino, previous)
        self.assertEqual(self.target.read_bytes(), Preview.payload)
        self.assert_unchanged()

    def test_untitled_export_is_independent_and_keeps_unsaved_text(self):
        other = self.document(None)
        other.edit('Untitled document')
        self.assertIsNot(self.note.printPreview, other.printPreview)
        self.assertEqual(other.exportPdf(str(self.folder), 'Copy.pdf', False), dict(saved=True))
        self.assertEqual((self.folder/'Copy.pdf').read_bytes(), Preview.payload)
        self.assertTrue(other.dirty)
        self.assertFalse(other.hasFile)
        self.assertEqual(other.editor_text, 'Untitled document')
        self.assertEqual(self.note.printPreview.renders, 0)
        self.assert_unchanged()

    def test_confirmation_is_scoped_to_operation_preview_and_unchanged_file(self):
        self.target.write_text('before')

        def save(replace):
            return self.note.saveAs(self.note.editor_text, str(self.folder), self.target.name, replace)

        self.assertTrue(save(False)['confirm'])
        self.assertIn('error', self.export(replace=True))
        self.assertTrue(self.export()['confirm'])
        self.assertIn('error', save(True))
        self.assertTrue(self.export()['confirm'])
        self.note.cancelReplace()
        self.assertIn('error', self.export(replace=True))
        self.assertTrue(self.export()['confirm'])
        self.note.printPreview.generation = 'second'
        self.assertIn('error', self.export(replace=True))
        self.assertTrue(self.export()['confirm'])
        self.target.write_text('newer version')
        self.assertIn('error', self.export(replace=True))
        self.assertIn('error', self.export(replace=True))
        self.assertEqual(self.target.read_text(), 'newer version')
        self.assertEqual(self.note.printPreview.renders, 0)
        self.assert_unchanged()

    def test_requires_a_current_preview_and_explicit_local_pdf_name(self):
        for name in ('', '.pdf', ' .pdf', 'Draft', 'Plan.pdf.txt', 'nested/x.pdf', '../x.pdf', 'a\0b.pdf'):
            with self.subTest(name=name):
                self.assertIn('error', self.note.exportPdf(str(self.folder), name, False))
        for directory in ('relative', str(self.folder/'..'), 'bad\0path'):
            self.assertIn('error', self.note.exportPdf(directory, self.target.name, False))
        self.assertTrue(self.note.exportPdf(str(self.folder/'missing'), self.target.name, False)['refresh'])
        preview = self.note.printPreview
        preview.generation = ''
        self.assertIn('error', self.export())
        preview.generation = 'current'
        preview.text = 'not current'
        self.assertIn('error', self.export())
        self.assertEqual(preview.renders, 0)
        self.assertFalse(self.target.exists())
        self.assert_unchanged()

    def test_refuses_the_opened_inode_and_original_name_even_after_replacement(self):
        alias = self.folder/'alias'
        alias.symlink_to(self.folder)
        self.assertIn('error', self.note.exportPdf(str(alias), self.source.name, False))
        original = self.source.read_bytes()
        self.source.rename(self.target)
        self.assertIn('error', self.export())
        self.assertIn('error', self.note.exportPdf(str(alias), self.source.name, False))
        self.assertFalse(self.source.exists())
        self.source.write_text('replacement')
        self.assertIn('error', self.note.exportPdf(str(self.folder), self.source.name, False))
        self.assertIn('error', self.note.exportPdf(str(alias), self.source.name, True))
        self.assertEqual(self.source.read_text(), 'replacement')
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.note.printPreview.renders, 0)

    def test_refuses_links_recovery_files_and_non_regular_targets(self):
        for name in ('notes-windows.json', 'notes-document.' + 'a'*32 + '.json'):
            (self.folder/name).write_text('keep')
        for path in [self.source, *self.folder.glob('notes-*.json')]:
            before = path.read_bytes()
            self.assertIn('error', self.note.exportPdf(str(self.folder), path.name, False))
            for link in (self.target.symlink_to, self.target.hardlink_to):
                link(path)
                self.assertIn('error', self.export())
                self.assertIn('error', self.export(replace=True))
                self.target.unlink()
            self.assertEqual(path.read_bytes(), before)
        os.mkfifo(self.target)
        self.assertIn('error', self.export())
        self.target.unlink()
        self.target.mkdir()
        self.assertIn('error', self.export())
        self.assert_unchanged()

    def test_failed_render_or_late_file_change_does_not_write(self):
        preview = self.note.printPreview
        with patch.object(preview, 'pdf_bytes', side_effect=ValueError('Could not create the PDF. Try again.')):
            self.assertIn('error', self.export())
        self.assertFalse(self.target.exists())

        def concurrent_create():
            self.target.write_text('concurrent')
            return Preview.payload

        with patch.object(preview, 'pdf_bytes', side_effect=concurrent_create):
            self.assertIn('error', self.export())
        self.assertEqual(self.target.read_text(), 'concurrent')
        self.assert_unchanged()

    def test_recheck_folder_and_preview_even_for_a_new_file(self):
        preview = self.note.printPreview
        folder = self.folder/'Chosen'
        original = self.folder/'Moved'
        folder.mkdir()

        def redirect():
            folder.rename(original)
            folder.mkdir()
            return Preview.payload

        def expire():
            preview.generation = ''
            return Preview.payload

        for operation in (redirect, expire):
            with patch.object(preview, 'pdf_bytes', side_effect=operation):
                self.assertIn('error', self.note.exportPdf(str(folder), 'New.pdf', False))
            self.assertFalse(list(folder.iterdir()) or list(original.iterdir()))
            self.assert_unchanged()

    def test_qsavefile_rolls_back_short_write_and_rechecks_before_commit(self):
        self.target.write_text('before')
        destination = self.target

        class ShortWrite(QSaveFile):
            def write(self, data):
                return super().write(data[:-1])

        class ConcurrentEdit(QSaveFile):
            def write(self, data):
                written = super().write(data)
                destination.write_text('concurrent')
                return written

        for writer, expected in ((ShortWrite, 'before'), (ConcurrentEdit, 'concurrent')):
            with patch('note_document.QSaveFile', writer):
                self.assertTrue(self.export()['confirm'])
                self.assertIn('error', self.export(replace=True))
                self.assertEqual(self.target.read_text(), expected)
                self.assertCountEqual(self.folder.iterdir(), [self.note.record, self.source, self.target])
                self.assert_unchanged()
