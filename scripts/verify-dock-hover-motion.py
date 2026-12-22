#!/usr/bin/env python3
"""Measure the Dock follower during a continuous triangular pointer sweep."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
from PySide6.QtCore import QEventLoop, QTimer, Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

ROOT = Path(__file__).resolve().parents[1]
app = QGuiApplication([])
with TemporaryDirectory() as temp:
    path = Path(temp) / 'Follow.qml'
    path.write_text('''import QtQuick
import "''' + (ROOT / 'shell').as_uri() + '''" as Shell
Item {
    id: root
    width: 100; height: 100
    property real goal: 0
    property alias output: motion.value
    property alias duration: motion.duration
    property alias animated: motion.animated
    property bool active: motion.follow.running
    Shell.DockHoverMotion {
        id: motion
        targetValue: root.goal
        duration: ''' + str(json.loads((ROOT / 'ui/tokens.json').read_text())['motion']['control']) + '''
    }
    Rectangle { width: 50; height: 50; x: motion.value * 50 }
}''')
    view = QQuickView()
    view.setSource(QUrl.fromLocalFile(str(path)))
    assert view.status() == QQuickView.Ready
    view.show()
    QTest.qWait(80)
    root = view.rootObject()

    def sweep(interval):
        samples = []
        loop = QEventLoop()
        timer = QTimer()
        timer.setTimerType(Qt.PreciseTimer)
        start = monotonic()

        def update():
            elapsed = (monotonic() - start) * 1000
            target = max(0, 1 - abs(elapsed - 180) / 180)
            root.setProperty('goal', target)
            samples.append((elapsed, target, root.property('output')))
            if elapsed >= 510:
                loop.quit()

        timer.timeout.connect(update)
        timer.start(interval)
        loop.exec()
        timer.stop()
        peak = max(samples, key=lambda row: row[2])
        center = max(samples, key=lambda row: row[1])
        print(interval, 'ms input, peak', peak, 'center', center)
        assert all(0 <= value <= 1 for _, _, value in samples)
        assert peak[2] > 0.8 and center[2] > 0.65, samples
        assert not root.property('active') and root.property('output') == 0

    for interval in (4, 8, 16, 32):
        sweep(interval)
    root.setProperty('goal', 1)
    assert root.property('active')
    # An HD sweep can start while a neighbor is easing back. Its target
    # may not change again when the strip switches to direct tracking.
    duration = root.property('duration')
    root.setProperty('duration', 0)
    assert not root.property('active') and root.property('output') == 1
    root.setProperty('goal', 0.5)
    assert not root.property('active') and root.property('output') == 0.5
    root.setProperty('duration', duration)
    assert not root.property('active')
    root.setProperty('goal', 1)
    assert root.property('active')
    root.setProperty('animated', False)
    assert not root.property('active') and root.property('output') == 1
    root.setProperty('goal', -1)
    assert not root.property('active') and root.property('output') == -1
