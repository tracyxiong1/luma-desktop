#!/usr/bin/env python3
"""Control the history reply order while exercising the actual QML focus path."""

from collections import deque
import os
from pathlib import Path
import sys

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'shell'))

from PySide6.QtCore import QObject, QUrl, Qt, Signal
from PySide6.QtGui import QGuiApplication, QInputMethodEvent
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtTest import QTest

from clipboard_history import ClipboardHistory
from main import ClipboardHistoryModel


class HistoryTransport(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.ready = True
        self.sequence = 0
        self.requests = deque()
        self.copies = []

    def command(self, command, *, query, operation, entry=None):
        assert command == 'clipboard_history' and operation in ('list', 'copy')
        self.sequence += 1
        if operation == 'copy':
            self.copies.append(entry)
        else:
            self.requests.append((self.sequence, query))
        return self.sequence

    def answer(self, controller, query, entry=None, *, status='accepted'):
        number, requested_query = self.requests.popleft()
        assert requested_query == query, (requested_query, query)
        rows = [dict(id=entry, preview=entry)] if entry else []
        controller.reply(dict(id=number, status=status, history=dict(
            available=True, enabled=True, count=3, rows=rows)))
        QTest.qWait(30)


def main():
    app = QGuiApplication([])
    transport = HistoryTransport()
    controller = ClipboardHistory(transport, ClipboardHistoryModel(transport))
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty('testHistory', controller)
    engine.loadData(b'''
import QtQuick
import QtQuick.Window
import "."

Window {
    width: 400
    height: 520
    visible: true
    property Item searchField: historyPage.searchField
    property Item backButton: historyPage.backButton
    property QtObject theme: QtObject {
        property var tokens: ({space: {sm: 4}, font: {subtitle: 16},
                               colors: {text: "black", muted: "gray", errorStrong: "red"}})
    }
    ClipboardHistoryPage {
        id: historyPage
        anchors.fill: parent
        controller: testHistory
        listHeightLimit: 170
    }
}
''', QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1]/'shell/ClipboardFocusVerifier.qml')))
    assert engine.rootObjects(), 'the clipboard page did not load'
    window = engine.rootObjects()[0]
    assert isinstance(window, QQuickWindow)
    editor = window.property('searchField')
    back = window.property('backButton')
    window.requestActivate()
    controller.watch(True)
    controller.timer.stop()  # All replies and refreshes in this probe are explicit.
    transport.answer(controller, '', 'initial')

    def search(query):
        editor.forceActiveFocus()
        editor.setProperty('text', query)
        app.processEvents()
        assert editor.property('activeFocus')
        QTest.keyClick(window, Qt.Key.Key_Down)
        assert editor.property('activeFocus'), 'the old result received focus before the requested reply'

    search('sample')
    transport.answer(controller, 'sample', 'sample 6')
    assert window.activeFocusItem().property('entryId') == 'sample 6', 'Down was lost while the search was pending'
    print('Down focuses the first result of the exact pending query', flush=True)

    search('stale')
    editor.setProperty('text', 'current')
    transport.answer(controller, 'stale', 'stale entry')
    transport.answer(controller, 'current', 'current entry')
    assert editor.property('activeFocus'), 'editing did not cancel the earlier Down'
    print('a query edit cancels the deferred focus change', flush=True)

    search('leave')
    back.forceActiveFocus()
    transport.answer(controller, 'leave', 'leave entry')
    assert back.property('activeFocus'), 'a late result took focus from Back'
    print('leaving the search field cancels the deferred focus change', flush=True)

    search('empty')
    transport.answer(controller, 'empty')
    assert editor.property('activeFocus'), 'an empty result took focus from search'
    controller.refresh()
    transport.answer(controller, 'empty', 'later entry')
    assert editor.property('activeFocus'), 'a later list update replayed the old Down'
    print('an empty response consumes the deferred focus change without replay', flush=True)

    search('failed')
    transport.answer(controller, 'failed', status='rejected')
    assert editor.property('activeFocus') and controller.view['failed']
    controller.refresh()
    transport.answer(controller, 'failed', 'later entry')
    assert editor.property('activeFocus'), 'a retry of the failed query replayed the old Down'
    print('a failed response cancels deferred focus before the next refresh', flush=True)

    QTest.keyClick(window, Qt.Key_A, Qt.MetaModifier)
    assert editor.property('selectedText') == 'failed' and not transport.requests
    QTest.keyClick(window, Qt.Key_B)
    transport.answer(controller, 'b', 'edited')
    QTest.keyClick(window, Qt.Key_Z, Qt.MetaModifier)
    transport.answer(controller, 'failed', 'restored')
    assert editor.property('text') == 'failed'
    QTest.keyClick(window, Qt.Key_End)
    app.sendEvent(editor, QInputMethodEvent('p', []))
    assert editor.property('inputMethodComposing')
    QTest.keyClick(window, Qt.Key_A, Qt.MetaModifier)
    assert not editor.property('selectedText') and not transport.requests
    app.sendEvent(editor, QInputMethodEvent('', []))
    editor.setProperty('readOnly', True)
    QTest.keyClick(window, Qt.Key_Backspace, Qt.MetaModifier)
    assert editor.property('text') == 'failed' and not transport.requests
    editor.setProperty('readOnly', False)
    QTest.keyClick(window, Qt.Key_Down)
    assert window.activeFocusItem().property('entryId') == 'restored'
    QTest.keyClick(window, Qt.Key_Up)
    assert editor.hasActiveFocus()
    QTest.keyPress(window, Qt.Key_Return)
    assert not transport.copies
    QTest.keyRelease(window, Qt.Key_Return)
    assert transport.copies == ['restored']
    print('Command edits preserve composition, result navigation and Enter release', flush=True)
    controller.watch(False)
    window.close()


if __name__ == '__main__':
    main()
