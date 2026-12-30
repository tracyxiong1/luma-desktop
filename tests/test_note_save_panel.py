"""Keyboard entry, navigation and cancellation in the Notes save window."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class NoteSavePanelTest(unittest.TestCase):
    def test_save_and_save_as(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       LUMA_IME_STATE_LOG=str(Path(home)/'.ime.json'),
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=25, check=True)


def probe():
    shell = Path(__file__).resolve().parents[1]/'shell'
    sys.path.insert(0, str(shell))
    from main import Appearance, OutputObserver, Probe
    from notes_windows import NotesWindows
    from PySide6.QtCore import QPoint, Qt, QUrl
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QSignalSpy, QTest
    from PySide6.QtWidgets import QApplication

    def wait(predicate):
        deadline = time.monotonic() + 3
        while not predicate():
            assert time.monotonic() < deadline
            QTest.qWait(10)

    def projection(slot=1):
        path = Path.home()/('.ime.json' if slot == 1 else f'.ime-{slot}.json')
        return json.loads(path.read_text())['note']

    def visible_item(parent, name):
        if parent.isVisible():
            if parent.objectName() == name:
                return parent
            for child in parent.childItems():
                if item := visible_item(child, name):
                    return item

    def click(item):
        rendered = QSignalSpy(picker.frameSwapped)
        picker.update()
        assert rendered.wait(2000)
        center = item.mapToScene(item.boundingRect().center()).toPoint()
        QTest.mouseClick(picker, Qt.LeftButton, Qt.NoModifier, center)

    def pick_place(icon):
        click(picker.findChild(QQuickItem, 'noteSaveLocation'))
        choice = 'noteSaveChoice' + icon
        wait(lambda: visible_item(picker.contentItem(), choice))
        click(visible_item(picker.contentItem(), choice))
        wait(lambda: not picker.property('promptOpen') and name.hasActiveFocus())

    def activate_parent():
        window.requestActivate()  # Offscreen Qt has no compositor to reactivate the parent.
        assert QTest.qWaitForWindowActive(window)
        wait(editor.hasActiveFocus)

    def check_primary(name):
        cancel = picker.findChild(QQuickItem, 'noteFileCancel')
        submit = picker.findChild(QQuickItem, name)
        wait(lambda: cancel.isVisible() and submit.isVisible() and submit.x() >= cancel.x() + cancel.width())
        assert submit.property('primary') and not cancel.property('primary')

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=800, height=600))])
    windows = NotesWindows(None, Appearance(app), outputs, shell/'Probe.qml', Probe)
    folder = Path.home()/'docs'
    folder.mkdir()
    path = Path.home()/'n.txt'
    try:
        assert windows.start(False)
        engine, _, note = windows.opened[1]
        window = engine.rootObjects()[0]
        assert QTest.qWaitForWindowActive(window)
        editor = window.findChild(QQuickItem, 'editor')
        editor.forceActiveFocus()
        QTest.keyClick(window, Qt.Key_A)
        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier)
        picker, = [w for w in app.topLevelWindows() if w.isVisible() and w.title() == 'Save Note']
        assert picker.transientParent() == window and QTest.qWaitForWindowActive(picker)
        name = picker.findChild(QQuickItem, 'noteSaveName')
        disclosure = picker.findChild(QQuickItem, 'noteSaveDisclosure')
        wait(lambda: name.hasActiveFocus() and name.property('selectedText') == 'Untitled')
        check_primary('noteSaveSubmit')
        for control in (picker.findChild(QQuickItem, 'noteSaveLocation'), disclosure):
            QTest.mouseMove(picker, QPoint(4, 4))
            wait(lambda: not control.property('hovered'))
            face = control.property('background')
            idle = face.property('color')
            QTest.mouseMove(picker, control.mapToScene(control.boundingRect().center()).toPoint())
            wait(lambda: control.property('hovered'))
            assert face.property('color') != idle and name.hasActiveFocus()
            QTest.mouseMove(picker, QPoint(4, 4))
            wait(lambda: face.property('color') == idle)
        assert projection()['target'] == 'save' and projection()['result'] is None
        assert picker.property('expanded') is False
        documents = Path(next(p['path'] for p in note.places if p['icon'] == 'Documents'))
        documents.mkdir()
        pick_place('Documents')
        assert picker.property('target') == str(documents/'Untitled.txt')
        QTest.keyClick(picker, Qt.Key_N)
        assert name.property('text') == 'n'
        pick_place('Home')
        assert picker.property('target') == str(path) and name.property('text') == 'n'
        for expanded in (True, False):
            # Expansion moves the button. Hit its actual position after layout.
            click(disclosure)
            wait(lambda: picker.property('expanded') is expanded)
            assert name.property('text') == 'n'
            if expanded:
                wait(lambda: picker.findChild(QQuickItem, 'noteNewFolder').isVisible())

        QTest.keyClick(picker, Qt.Key_Return)
        wait(lambda: not picker.isVisible())
        assert note.path == path and path.read_text() == 'a' and not note.dirty
        activate_parent()
        assert projection()['target'] == 'editor'
        assert projection()['result'] == dict(id=1, status='success', code='saved')
        QTest.keyClick(window, Qt.Key_B)
        assert note.editor_text == 'ab'
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert note.editor_text == 'a' and not note.dirty

        QTest.keyClick(window, Qt.Key_O, Qt.MetaModifier)
        assert QTest.qWaitForWindowActive(picker)
        check_primary('noteOpenSubmit')
        assert projection()['target'] == 'open'
        QTest.keyClick(picker, Qt.Key_Escape)
        wait(lambda: not picker.isVisible())
        activate_parent()
        assert note.path == path and not note.dirty

        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier)
        assert QTest.qWaitForWindowActive(picker)
        wait(lambda: name.hasActiveFocus() and name.property('selectedText') == 'n')
        assert name.property('text') == path.name
        QTest.keyClick(picker, Qt.Key_A, Qt.MetaModifier)
        QTest.keyClick(picker, Qt.Key_P, Qt.MetaModifier)
        assert name.property('selectedText') == name.property('text') == path.name
        QTest.keyClick(picker, Qt.Key_Escape)
        activate_parent()
        QTest.keyClick(window, Qt.Key_S, Qt.MetaModifier | Qt.ShiftModifier)
        assert QTest.qWaitForWindowActive(picker)
        wait(lambda: name.hasActiveFocus() and name.property('selectedText') == 'n')
        QTest.keyClick(picker, Qt.Key_R)
        QTest.keyClick(picker, Qt.Key_N, Qt.ControlModifier | Qt.ShiftModifier)
        wait(lambda: picker.activeFocusItem() and picker.activeFocusItem().property('placeholderText') == 'Folder name')
        QTest.keyClick(picker, Qt.Key_Q)
        QTest.keyClick(picker, Qt.Key_A, Qt.MetaModifier)
        assert picker.activeFocusItem().property('selectedText') == 'q'
        QTest.keyClick(picker, Qt.Key_Escape)
        wait(name.hasActiveFocus)
        QTest.mouseClick(picker, Qt.LeftButton, Qt.NoModifier,
                         disclosure.mapToScene(disclosure.boundingRect().center()).toPoint())
        wait(lambda: not picker.property('expanded'))
        QTest.keyClick(picker, Qt.Key_L, Qt.ControlModifier)
        wait(lambda: picker.activeFocusItem() and picker.activeFocusItem().property('selectedText') == str(Path.home()))
        for key in (Qt.Key_D, Qt.Key_O, Qt.Key_C, Qt.Key_S, Qt.Key_Return):
            QTest.keyClick(picker, key)
        wait(lambda: picker.property('target') == str(folder/'r.txt'))
        assert name.property('text') == 'r.txt'
        QTest.keyClick(picker, Qt.Key_Escape)
        wait(lambda: not picker.isVisible())
        assert note.path == path and path.read_text() == 'a' and not note.dirty
        assert not list(folder.iterdir()) and not (Path.home()/'r.txt').exists()

        activate_parent()
        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier)
        assert QTest.qWaitForWindowActive(picker)
        assert picker.property('target') == str(path)  # Cancel didn't remember docs.
        address = picker.findChild(QQuickItem, 'noteSavePath')
        listing = picker.findChild(QQuickItem, 'noteSaveListing')
        for modifier in (Qt.ControlModifier, Qt.MetaModifier):
            QTest.keyClick(picker, Qt.Key_G, modifier | Qt.ShiftModifier)
            wait(lambda: address.hasActiveFocus() and address.property('selectedText') == str(Path.home()))
            QTest.keyClick(picker, Qt.Key_A, modifier)
            assert address.property('selectedText') == str(Path.home())
            QTest.keyClick(picker, Qt.Key_Escape)
            wait(lambda: name.hasActiveFocus() and name.property('selectedText') == 'n')
        wait(lambda: listing.property('count') >= 3)
        QTest.keyClick(picker, Qt.Key_Down)
        wait(lambda: listing.hasActiveFocus() and listing.property('currentIndex') == 0)
        QTest.keyClick(picker, Qt.Key_Escape)
        wait(name.hasActiveFocus)
        QTest.keyClick(picker, Qt.Key_Down)
        QTest.keyClick(picker, Qt.Key_Down, Qt.ControlModifier)
        wait(lambda: name.hasActiveFocus() and picker.property('target') != str(path))
        QTest.keyClick(picker, Qt.Key_Up, Qt.ControlModifier)
        wait(lambda: name.hasActiveFocus() and picker.property('target') == str(path))
        QTest.keyClick(picker, Qt.Key_G, Qt.ControlModifier | Qt.ShiftModifier)
        wait(address.hasActiveFocus)
        for key in (Qt.Key_D, Qt.Key_O, Qt.Key_C, Qt.Key_S, Qt.Key_Return):
            QTest.keyClick(picker, key)
        wait(lambda: name.hasActiveFocus() and picker.property('target') == str(folder/path.name))
        QTest.keyClick(picker, Qt.Key_Return)
        wait(lambda: not picker.isVisible())
        copy = folder/path.name
        assert copy.read_text() == path.read_text() == 'a'

        activate_parent()
        QTest.keyClick(window, Qt.Key_N, Qt.ControlModifier | Qt.ShiftModifier)
        wait(lambda: 2 in windows.opened)
        engine, _, other = windows.opened[2]
        window = engine.rootObjects()[0]
        editor = window.findChild(QQuickItem, 'editor')
        assert QTest.qWaitForWindowActive(window)
        editor.forceActiveFocus()
        QTest.keyClick(window, Qt.Key_B)
        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier)
        picker, = [w for w in app.topLevelWindows() if w.isVisible() and w.title() == 'Save Note']
        assert QTest.qWaitForWindowActive(picker)
        name = picker.findChild(QQuickItem, 'noteSaveName')
        wait(lambda: picker.property('target') == str(folder/'Untitled.txt') and name.hasActiveFocus())
        QTest.keyClick(picker, Qt.Key_N)
        assert picker.property('target') == str(copy)

        def confirm():
            QTest.keyClick(picker, Qt.Key_Return)
            wait(lambda: picker.activeFocusItem() and picker.activeFocusItem().objectName() == 'noteReplaceCancel')

        def replace():
            confirm()
            QTest.keyClick(picker, Qt.Key_Tab)
            wait(lambda: picker.activeFocusItem() and picker.activeFocusItem().objectName() == 'noteReplaceSubmit')

        for key in (Qt.Key_Escape, Qt.Key_Return):
            confirm()
            QTest.keyClick(picker, key)
            wait(lambda: name.hasActiveFocus() and name.property('selectedText') == 'n')
            assert other.dirty and copy.read_text() == 'a'
        replace()
        copy.write_text('edited elsewhere')
        QTest.keyClick(picker, Qt.Key_Return)
        wait(lambda: name.hasActiveFocus() and picker.property('error'))
        assert other.dirty and copy.read_text() == 'edited elsewhere'
        assert projection(2)['result'] == dict(id=1, status='error', code='save_conflict')
        replace()
        QTest.keyClick(picker, Qt.Key_Return)
        wait(lambda: not picker.isVisible())
        assert not other.dirty and other.path == copy and copy.read_text() == 'b'
        assert projection(2)['result'] == dict(id=2, status='success', code='saved')
        assert path.read_text() == 'a'

        # Opening a document in a different folder does not reset Save As.
        activate_parent()
        other.openNote(QUrl.fromLocalFile(str(path)))
        assert other.path == path
        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier)
        wait(lambda: picker.isVisible() and picker.property('target') == str(copy))
        QTest.keyClick(picker, Qt.Key_Escape)
        wait(lambda: not picker.isVisible())

        # A different directory at a remembered path must not receive a new document.
        activate_parent()
        QTest.keyClick(window, Qt.Key_N, Qt.ControlModifier)
        folder.rename(folder.with_name('moved'))
        folder.mkdir()
        QTest.keyClick(window, Qt.Key_S, Qt.ControlModifier)
        wait(lambda: picker.isVisible() and picker.property('target') == str(Path.home()/'Untitled.txt'))
        QTest.keyClick(picker, Qt.Key_Escape)
        assert not list(folder.iterdir())
    finally:
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
