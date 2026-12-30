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

    def test_picker_save_receipts_ignore_prompts_and_share_the_regular_sequence(self):
        note = self.opened()
        note.edit('draft')
        other = self.folder/'other.txt'
        other.write_text('old')
        def submit(replace=False):
            return note.saveAs(note.editor_text, str(self.folder), other.name, replace)
        self.assertTrue(submit()['confirm'])
        self.assertIsNone(note.save_result)
        other.write_text('newer')
        self.assertIn('error', submit(True))
        self.assertEqual(note.save_result, dict(id=1, status='error', code='save_conflict'))
        self.assertEqual(other.read_text(), 'newer')
        self.assertTrue(submit()['confirm'])
        self.assertEqual(note.save_result['id'], 1)
        self.assertTrue(submit(True)['saved'])
        self.assertEqual(note.save_result, dict(id=2, status='success', code='saved'))
        self.assertEqual(other.read_text(), 'draft')
        note.save('next')
        self.assertEqual(note.save_result, dict(id=3, status='success', code='saved'))
        self.assertIn('error', note.saveAs('bad', str(self.folder/'missing'), 'file.txt', False))
        self.assertEqual(note.save_result, dict(id=4, status='error', code='save_failed'))
        self.assertIn('error', note.saveAs('bad', str(self.folder), '/', False))
        self.assertEqual(note.save_result, dict(id=5, status='error', code='invalid_note'))
        self.assertEqual(other.read_text(), 'next')

    def test_missing_folder_and_save_as_use_visible_file_name(self):
        note = self.opened()
        folder = self.folder/'Documents'
        note.edit('audit two')
        self.assertTrue(note.inspectFolder(str(folder), False)['missing'])
        self.assertTrue(note.saveAs(note.editor_text, str(folder), 'second.txt', False)['refresh'])
        self.assertTrue(note.dirty)
        self.assertFalse(folder.exists())
        self.assertNotIn('error', note.inspectFolder(str(folder), True))
        for directory in (folder, self.folder):
            result = note.saveAs(note.editor_text, str(directory), 'second.txt', False)
            self.assertTrue(result['saved'])
            self.assertEqual(note.path, directory/'second.txt')
            self.assertEqual(note.path.read_text(), 'audit two')
        self.assertFalse((self.folder/'Documents.txt').exists())
        self.assertEqual(self.path.read_text(), '初始')

    def test_create_folder_enters_only_a_new_child(self):
        note = self.opened()
        note.edit('草稿')
        child = self.folder/'项目 资料'
        result = note.createFolder(str(self.folder), child.name)
        self.assertTrue(child.is_dir())
        self.assertEqual(result, dict(path=str(child), parent=str(self.folder), url=QUrl.fromLocalFile(str(child))))
        link = self.folder/'shortcut'
        link.symlink_to(child)
        for entry in (child, self.path, link):
            with self.subTest(entry=entry):
                result = note.createFolder(str(self.folder), entry.name)
                self.assertEqual(result, dict(error='A file or folder with that name already exists.'))
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.path.read_text(), '初始')
        self.assertEqual(note.path, self.path)
        self.assertTrue(note.dirty)
        self.assertEqual(note.editor_text, '草稿')

    def test_create_folder_rejects_invalid_names_and_parents(self):
        note = self.opened()
        parent = self.folder/'parent'
        parent.mkdir()
        for name in ('', ' \t', '.', '..', 'nested/child', '../outside', str(self.folder/'other'), 'a\0b'):
            with self.subTest(name=name):
                self.assertEqual(set(note.createFolder(str(parent), name)), {'error'})
        for directory in ('relative', str(parent/'..'), str(self.folder/'missing'), str(self.path), 'bad\0path'):
            with self.subTest(directory=directory):
                self.assertEqual(set(note.createFolder(directory, 'child')), {'error'})
        self.assertCountEqual(self.folder.iterdir(), [self.path, parent])
        self.assertEqual(list(parent.iterdir()), [])

    def test_replace_confirmation_is_bound_to_one_unchanged_file(self):
        note = self.opened()
        other = self.folder/'README'
        other.write_text('keep')
        note.edit('new')
        def save(name, replace=False):
            return note.saveAs(note.editor_text, str(self.folder), name, replace)
        self.assertTrue(save(other.name)['confirm'])
        note.cancelReplace()
        self.assertIn('error', save(other.name, True))
        self.assertIsNone(note.save_result)
        self.assertEqual(other.read_text(), 'keep')
        self.assertTrue(save(other.name)['confirm'])
        other.write_text('changed')
        self.assertIn('error', save(other.name, True))
        self.assertEqual(note.save_result, dict(id=1, status='error', code='save_conflict'))
        self.assertEqual(other.read_text(), 'changed')
        self.assertTrue(save(other.name)['confirm'])
        self.assertIn('error', save(self.path.name, True))
        self.assertEqual(self.path.read_text(), '初始')
        self.assertTrue(save(other.name)['confirm'])
        other.unlink()
        other.symlink_to(self.path)
        self.assertIn('error', save(other.name, True))
        self.assertTrue(other.is_symlink())
        self.assertEqual(self.path.read_text(), '初始')
        other.unlink()
        other.write_text('changed')
        self.assertTrue(note.dirty)
        self.assertIn('error', save('../escape.txt'))
        self.assertTrue(save(other.name)['confirm'])
        self.assertTrue(save(other.name, True)['saved'])
        self.assertEqual(other.read_text(), 'new')

    def test_save_as_checks_original_through_a_folder_alias(self):
        note = self.opened(profile=True)
        note.edit('本地草稿')
        alias = self.folder/'Alias'
        alias.symlink_to('.', target_is_directory=True)
        peer = self.folder/'peer'
        peer.write_text('外部修订')
        peer.replace(self.path)
        revision = self.path.stat()
        for attempt, directory in enumerate((self.folder, alias), 1):
            previous = note.save_result
            self.assertTrue(note.saveAs(note.editor_text, str(directory), self.path.name, False)['confirm'])
            self.assertEqual(note.save_result, previous)
            response = note.saveAs(note.editor_text, str(directory), self.path.name, True)
            self.assertEqual(note.save_result, dict(id=attempt, status='error', code='save_conflict'))
            self.assertIn('changed on disk', response.get('error', ''))
            self.assertEqual(self.path.stat().st_ino, revision.st_ino)
            self.assertEqual(self.path.read_text(), '外部修订')
            self.assertEqual(note.editor_text, '本地草稿')
            self.assertTrue(note.dirty)
        self.assertTrue(note.saveAs(note.editor_text, str(alias), 'copy.txt', False)['saved'])
        self.assertEqual(note.save_result, dict(id=3, status='success', code='saved'))
        self.assertEqual((self.folder/'copy.txt').read_text(), '本地草稿')
        self.assertEqual(self.path.read_text(), '外部修订')
        self.assertFalse(note.dirty)

    def test_save_as_keeps_same_name_available_in_another_folder(self):
        note = self.opened()
        note.edit('draft')
        self.path.write_text('edited elsewhere')
        other = self.folder/'Other'
        other.mkdir()
        copy = other/self.path.name
        copy.write_text('other')
        self.assertTrue(note.saveAs(note.editor_text, str(other), copy.name, False)['confirm'])
        self.assertTrue(note.saveAs(note.editor_text, str(other), copy.name, True)['saved'])
        self.assertEqual(copy.read_text(), 'draft')
        self.assertEqual(self.path.read_text(), 'edited elsewhere')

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

    def test_read_only_advice_does_not_hide_other_save_failures(self):
        note = self.opened()
        note.edit('草稿')
        with patch('note_document.QSaveFile') as target:
            target.return_value.open.return_value = False
            target.return_value.errorString.return_value = 'No space'
            note.save(note.editor_text)
            self.assertEqual(note.message, 'The note could not be saved.')
            with patch('note_document.os.access', side_effect=[True, False]):
                note.save(note.editor_text)
            self.assertEqual(note.message, 'This file is read-only. Use Save As to keep your changes.')
        self.assertTrue(note.dirty)
        self.assertEqual(self.path.read_text(), '初始')
        self.assertTrue(note.saveAs(note.editor_text, str(self.folder), 'copy.txt', False)['saved'])
        self.assertEqual((self.folder/'copy.txt').read_text(), '草稿')
        self.assertEqual(self.path.read_text(), '初始')
