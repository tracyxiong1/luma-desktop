#!/usr/bin/env python3
"""Exercise the real Dock motion object across short launches and interruptions."""
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtTest import QTest


def main():
    app = QCoreApplication([])
    engine = QQmlEngine()
    source = Path(__file__).resolve().parents[1]/'shell/DockLaunchMotion.qml'
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(source)))
    motion = component.createWithInitialProperties(dict(starting=True, enabled=True, peak=10))
    assert motion, component.errorString()
    heights = []
    motion.liftChanged.connect(lambda: heights.append(motion.property('lift')))

    def change(key, value):
        assert motion.setProperty(key, value)

    def rising():
        QTest.qWait(100)
        assert motion.property('lift') > 3
        assert motion.property('moving')

    def landed():
        assert motion.property('lift') == 0 and not motion.property('moving')

    rising()
    heights.clear()
    heights.append(motion.property('lift'))
    change('starting', False)
    assert motion.property('lift') == heights[0]
    QTest.qWait(200)
    landed()
    assert len(heights) > 2 and heights == sorted(heights, reverse=True), heights
    QTest.qWait(550)
    landed()
    assert heights == sorted(heights, reverse=True)
    print('Early completion lands directly from the current height without a second bounce')

    change('starting', True)
    rising()
    change('starting', False)
    QTest.qWait(35)
    start = motion.property('lift')
    change('starting', True)
    assert motion.property('lift') == start
    rising()
    change('enabled', False)
    landed()
    change('enabled', True)
    QTest.qWait(250)
    landed()
    print('Retry stays continuous and re-enabling motion cannot replay a launch')

    change('starting', False)
    heights.clear()
    change('starting', True)
    QTest.qWait(800)
    assert motion.property('lift') == 0 and motion.property('moving')
    assert max(heights) == 10 and max(heights[heights.index(0)+1:]) == 4, heights
    heights.clear()
    QTest.qWait(420)
    assert max(heights) == 10 and motion.property('lift') > 0, heights
    change('starting', False)
    QTest.qWait(200)
    landed()
    heights.clear()
    QTest.qWait(1100)
    assert not heights
    print('Slow launches repeat after a rest and land when the launch ends')

    change('starting', True)
    QTest.qWait(800)
    assert motion.property('moving') and motion.property('lift') == 0
    change('enabled', False)
    QTest.qWait(500)
    landed()
    assert max(heights) == 10 and heights.count(10) == 1
    print('Reduced motion cancels a pending repeat during the rest')

    change('starting', False)
    change('enabled', True)
    heights.clear()
    change('starting', True)
    QTest.qWait(6100)
    landed()
    assert heights.count(10) == 6, heights
    print('A stalled launcher stops after six cycles')


if __name__ == '__main__':
    main()
