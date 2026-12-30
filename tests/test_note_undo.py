"""Real Notes TextArea undo boundaries and document shortcuts."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class NoteUndoTest(unittest.TestCase):
    def run_probe(self, scenario):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario], env=env, timeout=20, check=True)

    def test_save_boundaries(self):
        self.run_probe('save')

    def test_replace_boundaries(self):
        self.run_probe('replace')

    def test_compact_menu_and_find(self):
        self.run_probe('compact')

    def test_close_key_cancellation(self):
        self.run_probe('close')

    def test_print_keyboard_and_focus(self):
        self.run_probe('print')

    def test_print_destination(self):
        self.run_probe('pdf-name')


def print_destination_probe(window, note):
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    folder = Path.home()/'Lab'
    folder.mkdir()
    source = folder/'meeting.2026.txt'
    source.write_text('A test note')
    (folder/'prior.pdf').write_bytes(b'Unrelated data')
    (folder/'summary.txt').write_text('A different note')
    note.openNote(QUrl.fromLocalFile(str(source)))
    QTest.qWait(50)
    meta = Qt.MetaModifier
    QTest.keyClick(window, Qt.Key_P, meta)
    preview, = [w for w in QGuiApplication.allWindows() if w.isVisible() and w.objectName() == 'notePrint']
    assert QTest.qWaitForWindowActive(preview)
    QTest.keyClick(preview, Qt.Key_Return)
    picker, = [w for w in QGuiApplication.allWindows() if w.isVisible() and w.transientParent() == preview]
    assert QTest.qWaitForWindowActive(picker)
    name = picker.findChild(QQuickItem, 'noteSaveName')
    assert name.property('selectedText') == 'meeting.2026'
    for key in (Qt.Key_R, Qt.Key_Period, Qt.Key_P, Qt.Key_D, Qt.Key_F):
        QTest.keyClick(picker, key)
    assert name.property('text') == 'r.pdf'
    QTest.keyClick(picker, Qt.Key_A, meta)
    QGuiApplication.clipboard().setText('report.pdf.pdf')
    QTest.keyClick(picker, Qt.Key_V, meta)
    assert name.property('text') == 'report.pdf.pdf'
    QTest.keyClick(picker, Qt.Key_G, meta | Qt.ShiftModifier)
    QTest.qWait(40)
    QTest.keyClick(picker, Qt.Key_Escape)
    listing = picker.findChild(QQuickItem, 'noteSaveListing')
    for _ in range(100):
        if listing.property('count') == 3 and name.hasActiveFocus():
            break
        QTest.qWait(20)
    assert listing.property('count') == 3 and name.hasActiveFocus()
    for file in ('meeting.2026.pdf', 'prior.pdf', 'summary.pdf'):
        QTest.keyClick(picker, Qt.Key_Down)
        assert name.property('text') == file and picker.property('target') == str(folder/file)
    QTest.keyClick(picker, Qt.Key_Return)
    assert QTest.qWaitForWindowActive(window)
    assert (folder/'summary.pdf').read_bytes().startswith(b'%PDF-')
    assert (folder/'prior.pdf').read_bytes() == b'Unrelated data'
    assert (folder/'summary.txt').read_text() == 'A different note'
    assert source.read_text() == 'A test note' and note.path == source and not note.dirty


def print_choices(panel):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QAccessible
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    choices = [panel.findChild(QQuickItem, 'notePrint' + name) for name in ('A4', 'Letter', 'All', 'Current')]

    def check(paper, single):
        assert panel.property('paper') == paper and panel.property('singlePage') == single
        for item, selected in zip(choices, (paper == 'A4', paper == 'Letter', not single, single)):
            interface = QAccessible.queryAccessibleInterface(item)
            assert interface.role() == QAccessible.RadioButton and interface.state().checkable
            assert interface.state().checked == selected and item.property('checked') == selected

    check('A4', False)
    for _ in range(10):
        QTest.keyClick(panel, Qt.Key_Tab)
        if choices[0].hasActiveFocus():
            break
    for item, paper, single in zip(choices, ('A4', 'Letter', 'Letter', 'Letter'), (False, False, False, True)):
        assert item.property('visualFocus')
        QTest.keyClick(panel, Qt.Key_Space)
        check(paper, single)
        QTest.keyClick(panel, Qt.Key_Return)
        check(paper, single)
        QTest.keyClick(panel, Qt.Key_Tab)
    QTest.keyClick(panel, Qt.Key_Tab)
    assert panel.activeFocusItem().objectName() == 'notePrintSave'


def print_probe(window, note, editor):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest
    from note_print import MAX_LINE

    meta = Qt.MetaModifier

    def preview(text):
        assert editor.setProperty('text', text)
        QTest.keyClick(window, Qt.Key_A, meta)
        QTest.keyClick(window, Qt.Key_P, meta)
        panel, = [w for w in QGuiApplication.allWindows() if w.isVisible() and w.objectName() == 'notePrint']
        assert QTest.qWaitForWindowActive(panel)
        assert not window.property('documentReady') and editor.property('selectedText') == text
        return panel

    text = '\n'.join(f'Observation {i}' for i in range(100))
    panel = preview(text)
    assert panel.property('ready') and panel.property('pages') > 1
    print_choices(panel)
    panel.resize(276, 250)
    QTest.qWait(60)
    viewport = panel.findChild(QQuickItem, 'notePrintViewport')

    def position():
        return viewport.property('contentX'), viewport.property('contentY')

    QTest.keyClick(panel, Qt.Key_Equal, meta)
    QTest.qWait(60)
    x, y = position()
    assert 0 < x < viewport.width() and 0 < y < viewport.height(), (x, y)
    QTest.keyClick(panel, Qt.Key_Right, Qt.ShiftModifier)
    QTest.keyClick(panel, Qt.Key_Down)
    assert position()[0] > x and position()[1] > y and panel.property('page') == 0
    QTest.keyClick(panel, Qt.Key_End)
    assert position()[1] > viewport.height()
    QTest.keyClick(panel, Qt.Key_Home)
    assert position() == (x, y)
    QTest.keyClick(panel, Qt.Key_PageDown)
    assert panel.property('page') == 1 and position() == (x, y)
    QTest.keyClick(panel, Qt.Key_0, meta)
    QTest.qWait(60)
    assert position() == (0, 0)
    QTest.keyClick(panel, Qt.Key_Return)
    picker, = [w for w in QGuiApplication.allWindows() if w.isVisible() and w.transientParent() == panel]
    assert QTest.qWaitForWindowActive(picker) and picker.property('exporting')
    QTest.keyClick(picker, Qt.Key_W, meta)
    assert QTest.qWaitForWindowActive(panel) and panel.property('page') == 1
    QTest.keyClick(panel, Qt.Key_W, meta)
    assert QTest.qWaitForWindowActive(window) and editor.property('selectedText') == text
    assert note.dirty and not list(Path.home().glob('*.pdf'))
    panel = preview('x' * (MAX_LINE + 1))
    assert not panel.property('ready') and panel.property('error')
    QTest.keyClick(panel, Qt.Key_Return)
    assert QTest.qWaitForWindowActive(window) and editor.hasActiveFocus()
    assert note.dirty and editor.property('selectedText') == 'x' * (MAX_LINE + 1)


def compact_probe(window, editor):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QAccessible
    from PySide6.QtTest import QTest

    window.resize(336, 250)
    QTest.qWait(60)
    QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
    actions = window.activeFocusItem()
    assert actions.property('visualFocus')
    QTest.keyClick(window, Qt.Key_Space)
    QTest.keyClick(window, Qt.Key_Down)
    assert not actions.hasActiveFocus() and window.activeFocusItem().property('visualFocus')
    QTest.keyClick(window, Qt.Key_Escape)
    assert actions.property('visualFocus')
    QTest.keyClick(window, Qt.Key_Tab)
    assert editor.hasActiveFocus()

    QTest.keyClick(window, Qt.Key_F, Qt.MetaModifier)
    QTest.qWait(60)
    QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
    toggle = window.activeFocusItem()
    interface = QAccessible.queryAccessibleInterface(toggle)
    assert toggle.property('visualFocus') and interface.state().checkable and not interface.state().checked
    # The disclosure has a small glyph but must accept the surrounding click.
    below = toggle.mapToScene(toggle.boundingRect().center()).toPoint() + QPoint(0, 9)
    QTest.mouseClick(window, Qt.LeftButton, pos=below)
    assert window.property('replaceOpen') and interface.state().checked
    assert window.activeFocusItem().objectName() == 'noteFindQuery'
    QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
    QTest.keyClick(window, Qt.Key_Space)
    assert not window.property('replaceOpen') and not interface.state().checked
    QTest.keyClick(window, Qt.Key_Escape)
    assert editor.hasActiveFocus() and not window.property('findOpen')


def replace_probe(window, note, editor):
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    meta = Qt.MetaModifier
    path = Path.home()/'test.txt'
    original = '📎 abc 中文'
    path.write_text(original)
    note.openNote(QUrl.fromLocalFile(str(path)))
    QTest.qWait(30)
    QTest.keyClick(window, Qt.Key_A, meta)
    for key in (Qt.Key_P, Qt.Key_B):
        QTest.keyClick(window, key, meta)
        assert editor.property('selectedText') == original and not note.dirty
        if key == Qt.Key_P:
            preview = next(w for w in QGuiApplication.allWindows() if w.objectName() == 'notePrint')
            assert QTest.qWaitForWindowActive(preview) and preview.property('ready')
            assert not window.property('documentReady')
            QTest.keyClick(preview, Qt.Key_Escape)
            assert QTest.qWaitForWindowActive(window) and window.property('documentReady')
            assert editor.property('selectedText') == original and not note.dirty
    QTest.keyClick(window, Qt.Key_F, meta)
    query = window.findChild(QQuickItem, 'noteFindQuery')
    QTest.keyClick(window, Qt.Key_A)
    assert editor.property('selectedText') == original  # A manual selection isn't a stale match.
    QTest.keyClick(window, Qt.Key_Return)
    assert editor.property('selectedText') == 'a' and editor.property('selectionStart') == 3
    QTest.keyClick(window, Qt.Key_A, meta)
    QTest.keyClick(window, Qt.Key_J, meta)
    assert query.property('selectedText') == 'a'
    QTest.keyClick(window, Qt.Key_X)
    assert not editor.property('selectedText') and not window.property('matchSelected')
    QTest.keyClick(window, Qt.Key_Return)
    assert window.property('findMissing') and not note.dirty

    QTest.keyClick(window, Qt.Key_A, meta)
    QTest.keyClick(window, Qt.Key_A)
    QTest.keyClick(window, Qt.Key_Return)
    QTest.keyClick(window, Qt.Key_F, meta | Qt.AltModifier)
    assert window.activeFocusItem().objectName() == 'noteReplacement'
    QTest.keyClick(window, Qt.Key_Return)  # Empty replacement removes the match.
    assert note.editor_text == '📎 bc 中文' and window.property('findMissing')
    QTest.keyClick(window, Qt.Key_Return)
    assert note.editor_text == '📎 bc 中文' and path.read_text() == original
    QTest.keyClick(window, Qt.Key_Escape)
    QTest.keyClick(window, Qt.Key_Z, meta)
    assert note.editor_text == original and not note.dirty


def close_probe(windows, window, note):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    def command_w(target, kind, *, repeat=False):
        event = QKeyEvent(kind, Qt.Key_W, Qt.MetaModifier, 'w', repeat)
        QApplication.sendEvent(target, event)

    QTest.keyClick(window, Qt.Key_A)
    QTest.keyClick(window, Qt.Key_N, Qt.MetaModifier)
    second = windows.opened[2][0].rootObjects()[0]
    assert QTest.qWaitForWindowActive(second)
    assert note.editor_text == 'a' and note.dirty and not windows.opened[2][2].dirty
    command_w(second, QEvent.KeyPress)
    command_w(second, QEvent.KeyRelease, repeat=True)
    command_w(second, QEvent.KeyPress, repeat=True)
    assert second.isVisible() and not windows.opened[2][2].dirty
    window.requestActivate()
    assert QTest.qWaitForWindowActive(window)
    command_w(window, QEvent.KeyRelease)
    QTest.keyClick(window, Qt.Key_W)
    assert note.editor_text == 'aw'  # An unrelated w immediately after focus transfer must type.
    second.requestActivate()
    assert QTest.qWaitForWindowActive(second)
    command_w(second, QEvent.KeyRelease)
    assert second.isVisible()
    command_w(second, QEvent.KeyPress)
    QTest.keyClick(second, Qt.Key_Escape)
    command_w(second, QEvent.KeyRelease)
    assert second.isVisible()
    command_w(second, QEvent.KeyPress)
    assert second.isVisible()
    command_w(second, QEvent.KeyRelease)
    QTest.qWait(50)
    assert set(windows.opened) == {1} and note.editor_text == 'aw'


def probe(scenario):
    shell = Path(__file__).resolve().parents[1]/'shell'
    sys.path.insert(0, str(shell))
    from main import Appearance, OutputObserver, Probe
    from notes_windows import NotesWindows
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QAccessible
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    if scenario in ('compact', 'print'):
        QAccessible.setActive(True)
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=800, height=600))])
    windows = NotesWindows(None, Appearance(app), outputs, shell/'Probe.qml', Probe)
    try:
        assert windows.start(False)
        engine, _, note = windows.opened[1]
        window = engine.rootObjects()[0]
        editor = window.findChild(QQuickItem, 'editor')
        assert QTest.qWaitForWindowActive(window)
        editor.forceActiveFocus()
        if scenario == 'compact':
            return compact_probe(window, editor)
        if scenario == 'replace':
            return replace_probe(window, note, editor)
        if scenario == 'close':
            return close_probe(windows, window, note)
        if scenario == 'print':
            return print_probe(window, note, editor)
        if scenario == 'pdf-name':
            return print_destination_probe(window, note)
        assert scenario == 'save'
        path = Path.home()/'test.txt'
        QTest.keyClick(window, Qt.Key_A)
        note.save(note.editor_text, QUrl.fromLocalFile(str(path)))
        assert path.read_text() == 'a' and not note.dirty
        QTest.keyClick(window, Qt.Key_B)
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert note.editor_text == 'a' and not note.dirty, note.editor_text
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert note.editor_text == '' and note.dirty
        for _ in range(2):
            QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        assert note.editor_text == 'ab' and note.dirty
        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier)
        assert path.read_text() == 'ab' and not note.dirty
        QTest.keyClick(window, Qt.Key_C)
        # A regular file cannot be the parent. This failed save must not split c and d.
        note.save(note.editor_text, QUrl.fromLocalFile(str(path/'copy.txt')))
        assert note.dirty and note.message
        QTest.keyClick(window, Qt.Key_D)
        assert note.editor_text == 'abcd'
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert note.editor_text == 'ab' and not note.dirty and path.read_text() == 'ab'

        QTest.keyClick(window, Qt.Key_Left, Qt.ShiftModifier)
        assert editor.property('selectedText') == 'b' and editor.property('cursorPosition') == 1
        copy = Path.home()/'copy.txt'
        note.save(note.editor_text, QUrl.fromLocalFile(str(copy)))
        assert note.path == copy and copy.read_text() == 'ab'
        assert editor.property('selectedText') == 'b' and editor.property('cursorPosition') == 1
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        assert note.editor_text == 'abcd' and note.dirty and copy.read_text() == 'ab'
        meta = Qt.MetaModifier
        QTest.keyClick(window, Qt.Key_Z, meta)
        assert note.editor_text == 'ab' and not note.dirty
        QTest.keyClick(window, Qt.Key_Z, meta | Qt.ShiftModifier)
        assert note.editor_text == 'abcd' and note.dirty
        QTest.keyClick(window, Qt.Key_A, meta)
        assert editor.property('selectedText') == 'abcd'
        QTest.keyClick(window, Qt.Key_F, meta)
        assert window.property('findOpen')
        QTest.keyClick(window, Qt.Key_A)
        QTest.qWait(300)
        assert not window.property('findMissing')
        QTest.keyClick(window, Qt.Key_G, meta)
        assert editor.property('selectedText') == 'a'
        QTest.keyClick(window, Qt.Key_Escape)
        assert not window.property('findOpen') and note.editor_text == 'abcd'
        QTest.keyClick(window, Qt.Key_S, meta)
        assert not note.dirty and copy.read_text() == 'abcd'
    finally:
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe(sys.argv[2])
    else:
        unittest.main()
