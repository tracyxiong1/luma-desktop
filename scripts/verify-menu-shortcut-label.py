"""Exercise the actual Shell shortcut label without sending any global keys."""
import json
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QPoint, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

ROOT = Path(__file__).resolve().parents[1]


def main():
    app = QGuiApplication([])
    view = QQuickView()
    view.rootContext().setContextProperty('theme', {'tokens': json.loads((ROOT/'ui/tokens.json').read_text())})
    view.setInitialProperties(dict(shortcut='', alignKey=True, width=260, height=28))
    view.setSource(QUrl.fromLocalFile(str(ROOT/'shell/MenuShortcutLabel.qml')))
    label = view.rootObject()
    assert label, view.errors()
    view.show()
    QTest.qWait(30)
    cases = {
        'Super+Shift+Left / Right': '⇧⌘ ← / →',
        'Shift+Super+Alt+Ctrl+A': '⌃⌥⇧⌘ A',
        'Ctrl+Super+Left': '⌃⌘ ←',
        'Ctrl+=': '⌃ =',
        'Ctrl+-': '⌃ -',
        'Ctrl+0': '⌃ 0',
        'Ctrl+/': '⌃ /',
        'Ctrl++': '⌃ +',
        'Alt+Tab': '⌥ ⇥',
        'Ctrl+Home': '⌃ ↖',
        'Ctrl+End': '⌃ ↘',
        'Shift+Delete': '⇧ ⌦',
        'Alt+Backspace': '⌥ ⌫',
        'Ctrl+Escape': '⌃ ⎋',
        'Meta+Y': 'Meta+Y',
        'Ctrl+Ctrl+Y': 'Ctrl+Ctrl+Y',
        'F11': 'F11',
    }
    control_widths = set()
    for binding, expected in cases.items():
        label.setProperty('shortcut', binding)
        assert label.property('symbol') == expected, (binding, label.property('symbol'))
        if binding in ('Ctrl+=', 'Ctrl+-', 'Ctrl+0', 'Ctrl++', 'Ctrl+/'):
            assert label.property('leadingControl'), binding
            control_widths.add(label.property('implicitWidth'))
        QTest.mouseMove(view, QPoint(235, 14))
        QTest.qWait(20)
        assert label.property('text') == binding, (binding, label.property('text'))
        QTest.mouseMove(view, QPoint(-10, 14))
        QTest.qWait(20)
        assert label.property('shortcut') == binding
        if expected != binding:
            assert label.property('text') != binding, binding
    assert len(control_widths) == 1, control_widths
    print(len(cases), 'menu bindings passed')
    view.close()


if __name__ == '__main__':
    main()
