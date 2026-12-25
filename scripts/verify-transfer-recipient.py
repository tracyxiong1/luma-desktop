"""Exercise recipient identity across real Qt combo box model replacements."""
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'continuity'))


def exercise(home):
    os.environ.update(HOME=home, XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home,
                      QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
    from main import Appearance, QGuiApplication, QQmlApplicationEngine, QUrl, Transfer
    from PySide6.QtCore import QObject, Qt
    from PySide6.QtTest import QTest

    app = QGuiApplication([sys.argv[0]])
    engine = QQmlApplicationEngine()
    transfer = Transfer(app)
    engine.rootContext().setContextProperty('transfer', transfer)
    engine.rootContext().setContextProperty('theme', Appearance(app))
    engine.load(QUrl.fromLocalFile(str(ROOT/'continuity/Continuity.qml')))
    window, = engine.rootObjects()
    controls = window.findChildren(QObject)
    peer, = [c for c in controls if c.property('valueRole') == 'fingerprint']
    send = next(c for c in controls if c.property('text') == 'Send')
    send.click()
    outgoing = next(c for c in controls if c.property('placeholderText') == 'Paste or type text to send')
    saves = [c for c in controls if c.inherits('QQuickAbstractButton')
             and c.property('text') in ('Save text transfer…', 'Save file transfer…')]
    assert len(saves) == 2
    outgoing.setProperty('text', 'Private draft')
    attachment = QUrl.fromLocalFile(str(Path(home)/'draft.txt'))
    assert window.setProperty('attachment', attachment)
    first, second = [dict(name='Laptop', fingerprint=c*40) for c in 'AB']

    def publish(*devices):
        transfer.peers = list(devices)
        transfer.update('Updated')
        QTest.qWait(30)

    publish(first)
    assert peer.property('currentValue') == first['fingerprint']
    publish(first, second)
    peer.forceActiveFocus()
    QTest.keyClick(window, Qt.Key_Down)
    assert peer.property('currentValue') == second['fingerprint']
    assert peer.property('displayText').startswith('BBBBBBBB')
    assert all(button.property('enabled') for button in saves)
    publish(second, first)
    assert peer.property('currentValue') == second['fingerprint'], 'recipient changed on reorder'
    publish(first)
    assert peer.property('currentIndex') == -1, 'recipient silently replaced after removal'
    assert not any(button.property('enabled') for button in saves)
    publish()
    publish(second, first)
    assert peer.property('currentIndex') == -1
    assert not any(button.property('enabled') for button in saves)
    assert outgoing.property('text') == 'Private draft' and window.property('attachment') == attachment
    peer.forceActiveFocus()
    QTest.keyClick(window, Qt.Key_Down)
    assert peer.property('currentValue') == second['fingerprint']
    assert all(button.property('enabled') for button in saves)
    # A fresh window opened with multiple peers must start without a recipient.
    engine.load(QUrl.fromLocalFile(str(ROOT/'continuity/Continuity.qml')))
    fresh, = [item for item in engine.rootObjects() if item != window]
    initial, = [c for c in fresh.findChildren(QObject) if c.property('valueRole') == 'fingerprint']
    assert initial.property('count') == 2 and initial.property('currentIndex') == -1
    assert not initial.property('ready')
    print('recipient preserved on reorder, removed recipient blocks both drafts until reselection')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as home:
        exercise(home)
