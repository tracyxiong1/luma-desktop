"""Folder conflict handling in the actual Files window and at worker commit boundaries."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid


FILES = Path(__file__).resolve().parents[1] / 'files'


def folders(home):
    source, target = home/'From'/'Reports', home/'To'/'Reports'
    (source/'June').mkdir(parents=True)
    (target/'May').mkdir(parents=True)
    (source/'June'/'cost').write_text('42')
    (target/'May'/'cost').write_text('25')
    return source, target


class MergeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.source, self.target = folders(self.home)
        self.env = dict(HOME=temporary.name, XDG_STATE_HOME=str(self.home/'state'),
                        XDG_DATA_HOME=str(self.home/'data'))

    def test_paste_undo_and_redo(self):
        self.run_window()

    def test_chinese_conflict_and_result(self):
        self.run_window('--chinese')

    def run_window(self, *options):
        env = dict(self.env, XDG_RUNTIME_DIR=str(self.home), QT_QPA_PLATFORM='offscreen',
                   QT_QUICK_BACKEND='software', QT_QUICK_CONTROLS_STYLE='Fusion', QML_DISABLE_DISK_CACHE='1')
        subprocess.run([sys.executable, '-B', __file__, '--probe', *options], env=env, timeout=35, check=True)

    def merge(self, *, operation='copy', on_event=None):
        with patch.object(sys, 'path', [str(FILES), *sys.path]), patch.dict(os.environ, self.env):
            import task_worker as worker
            channel = worker.Channel()
            channel.poll = lambda: None
            channel.emit_task = on_event or (lambda task: None)
            channel.choice = lambda item: dict(item_id=item, choice='merge', apply_remaining=True)
            request = dict(operation=operation, id=str(uuid.uuid4()), source=str(self.source),
                           destination=str(self.target))
            task = worker.Task(request, channel, self.home, has_remaining=True)
            task.execute(request)
            self.assertFalse(task.conflict_rules, 'Merge must never become a rule for later conflicts')
            self.assertFalse(list(self.target.parent.glob('.luma-task-*')))
            return task.value

    def test_ordinary_tree_with_metadata_and_private_backup(self):
        self.target.chmod(0o750)
        (self.source/'.hidden').write_text('note')
        for path in (self.source/'June'/'cost', self.target/'May'/'cost'):
            os.utime(path, (1550000000, 1550000000))
        inode = self.target.stat().st_ino
        result = self.merge()
        self.assertEqual(result['state'], 'completed', result.get('message'))
        self.assertTrue(result['merged'] and result['undo_available'])
        self.assertEqual(Path(result['replaced']['path']).stat().st_ino, inode)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o750)
        self.assertEqual((self.target/'.hidden').read_text(), 'note')
        self.assertEqual((self.target/'June'/'cost').read_text(), '42')
        self.assertEqual((self.target/'May'/'cost').read_text(), '25')
        self.assertEqual((self.source/'June'/'cost').read_text(), '42')
        self.assertEqual((self.target/'May'/'cost').stat().st_mtime, 1550000000)
        self.assertEqual((self.target/'June'/'cost').stat().st_mtime, 1550000000)

    def refused(self, **kwargs):
        result = self.merge(**kwargs)
        self.assertEqual(result['state'], 'failed')
        self.assertFalse(result['mutations'])
        self.assertFalse(result['undo_available'])
        self.assertTrue(self.target.is_dir() and self.source.is_dir())
        return result['conflict']

    def test_unsafe_or_unsupported_merge_cannot_be_forced(self):
        self.assertFalse(self.refused(operation='move')['can_merge'])
        link = self.source/'June'/'link'
        link.symlink_to(self.target/'May')
        self.assertIn('symbolic link', self.refused()['merge_error'])
        link.unlink()
        os.mkfifo(link)
        self.assertFalse(self.refused()['can_merge'])
        link.unlink()
        os.link(self.target/'May'/'cost', link)
        self.assertIn('hard-linked', self.refused()['merge_error'])
        link.unlink()
        (self.source/'May').mkdir()
        conflict = self.refused()
        self.assertFalse(conflict['can_merge'])
        self.assertIn('same name', conflict['merge_error'])
        self.assertEqual((self.target/'May'/'cost').read_text(), '25')
        self.source = self.target/'May'
        self.assertFalse(self.refused()['can_replace'])

    def test_nested_edits_during_confirmation_or_before_backup(self):
        for phase in ('waiting_conflict', 'prepared'):
            for child in (self.target/'May'/'cost', self.source/'June'/'cost'):
                with self.subTest(phase=phase, child=child):
                    def edit(task):
                        if (task['state'] == phase or
                                (phase == 'prepared' and task['mutations'] and task['mutations'][0]['state'] == phase)):
                            before = child.stat()
                            child.write_text('77')
                            os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))

                    self.assertTrue(self.refused(on_event=edit)['can_merge'])
                    self.assertEqual(child.read_text(), '77')
                    self.assertFalse((self.target/'June').exists())
                    self.assertFalse(list((self.home/'data'/'Trash'/'info').glob('*.trashinfo')))

    def test_changed_stage_does_not_displace_the_destination(self):
        inode = self.target.stat().st_ino

        def edit(task):
            if task['state'] == 'committing' and not task['mutations']:
                (Path(task['stage'])/'payload'/'June'/'cost').write_text('91')

        self.refused(on_event=edit)
        self.assertEqual(self.target.stat().st_ino, inode)
        self.assertEqual((self.target/'May'/'cost').read_text(), '25')
        self.assertFalse((self.target/'June').exists())


def probe(chinese):
    sys.path.insert(0, str(FILES))
    from main import Appearance, FilesWindows, OutputObserver
    from menu_translations import FilesTranslator
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QAccessible
    from PySide6.QtQml import QQmlEngine
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    def wait(predicate):
        deadline = time.monotonic() + 7
        while not predicate():
            assert time.monotonic() < deadline
            QTest.qWait(20)

    source, target = Path.home()/'From'/'Reports', Path.home()/'To'/'Reports'
    inode = target.stat().st_ino
    app = QApplication([])
    assert app.platformName() == 'offscreen'
    if chinese:
        translator = FilesTranslator(app)
        assert app.installTranslator(translator)
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=1024, height=768))])
    windows = FilesWindows(Appearance(app, multiple_engines=True), outputs, None)
    try:
        assert windows.open(str(source.parent), 1)
        browser, _ = windows.opened[1]
        window, tasks = browser.window, browser.tasks
        assert QTest.qWaitForWindowActive(window)
        context = QQmlEngine.contextForObject(window)
        footer = context.objectForName('footerText')
        progress = context.objectForName('taskProgress')
        cancel = context.objectForName('cancelTask')

        def ready():
            return window.property('listShortcutEnabled') and not tasks.busy and browser.rowCount() == 1

        wait(ready)
        browser.select(0)
        QTest.keyClick(window, Qt.Key_C, Qt.ControlModifier)
        browser.go(str(target.parent))
        wait(ready)
        QTest.keyClick(window, Qt.Key_V, Qt.ControlModifier)
        keep = '两者都保留' if chinese else 'Keep Both'
        wait(lambda: tasks.conflict and window.activeFocusItem().property('text') == keep)
        paused = '拷贝已暂停，等待你的选择。' if chinese else 'Copy paused. Waiting for your choice.'
        assert footer.property('visible') and footer.property('text') == paused
        assert progress.property('visible') and not progress.property('animate')
        assert QAccessible.queryAccessibleInterface(progress).text(QAccessible.Text.Description) == paused
        assert cancel.property('visible') and cancel.property('text') == ('取消' if chinese else 'Cancel')
        accessible = QAccessible.queryAccessibleInterface(cancel)
        assert accessible.text(QAccessible.Text.Name) == ('取消文件任务' if chinese else 'Cancel file task')
        assert tasks.conflictCanMerge and not tasks.conflictCanPreview
        count = '1 项' if chinese else '1 item'
        assert all(count in item['details'] and '2 B' in item['details'] for item in tasks.conflictFiles)
        QTest.keyClick(window, Qt.Key_Tab)
        wait(lambda: window.activeFocusItem().property('text') == ('合并' if chinese else 'Merge'))
        QTest.keyClick(window, Qt.Key_Return)
        wait(lambda: ready() and tasks.canUndo)
        assert (target/'May'/'cost').read_text() == '25' and (target/'June'/'cost').read_text() == '42'
        merged = '已合并“Reports”。' if chinese else 'Merged “Reports”.'
        undo_label = '撤销合并“Reports”' if chinese else 'Undo Merge “Reports”'
        assert tasks.undoLabel == undo_label and footer.property('text') == merged
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        wait(lambda: ready() and tasks.canRedo and target.stat().st_ino == inode)
        assert (source/'June'/'cost').read_text() == '42' and not (target/'June').exists()
        assert (target/'May'/'cost').read_text() == '25'
        assert tasks.redoLabel == ('重做合并“Reports”' if chinese else 'Redo Merge “Reports”')
        assert footer.property('text') == ('已恢复原来的“Reports”。' if chinese else 'Restored original “Reports”.')
        (source/'June'/'cost').write_text('99')
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        wait(lambda: ready() and tasks.canUndo)
        assert (target/'June'/'cost').read_text() == '42' and (target/'May'/'cost').read_text() == '25'
        assert (source/'June'/'cost').read_text() == '99' and tasks.undoLabel == undo_label
        assert footer.property('text') == merged
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        wait(lambda: ready() and tasks.canRedo and target.stat().st_ino == inode)
        (target/'May'/'cost').write_text('81')
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        changed = '原件已发生变化' if chinese else 'original changed'
        wait(lambda: ready() and changed in tasks.message)
        assert (target/'May'/'cost').read_text() == '81' and not (target/'June').exists()
    finally:
        app.clipboard().clear()
        windows.quit()
        wait(lambda: not windows.opened)
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe('--chinese' in sys.argv)
    else:
        unittest.main()
