"""Measure software Files redraws using a private directory and fixed scroll offsets."""
import os
from pathlib import Path
import sys
import tempfile
import time


def measure(home):
    os.environ.update(HOME=str(home), QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
                      QSG_RENDER_LOOP='basic', XDG_CONFIG_HOME=str(home/'config'), XDG_DATA_HOME=str(home/'data'),
                      XDG_STATE_HOME=str(home/'state'), XDG_CACHE_HOME=str(home/'cache'))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'files'))
    import main as files
    from PySide6.QtCore import QObject, QPointF, Qt
    from PySide6.QtTest import QTest
    folder = home/'Documents'
    folder.mkdir()
    for i in range(400):
        (folder/f'Review {i:03d}.txt').touch()
    app = files.QGuiApplication([sys.argv[0]])
    app.setApplicationName('Luma Files')
    outputs = files.OutputObserver(app)
    outputs.update_areas([dict(name="bench", work_area=dict(x=0, y=0, width=804, height=600))])
    windows = files.FilesWindows(files.Appearance(app), outputs, None)
    browser = None
    try:
        assert windows.open(str(folder), 1, starting=True)
        browser, engine = windows.opened[1]
        window = browser.window
        window.resize(804, 600)
        view = window.findChild(QObject, 'files-list')
        deadline = time.monotonic() + 10
        while browser.busy or view.property('count') != 400:
            assert time.monotonic() < deadline, 'Files did not load the test directory'
            QTest.qWait(10)
        QTest.qWait(200)
        assert (window.width(), window.height()) == (804, 600)
        assert view.property('reuseItems') and view.property('rowHeight') == 26
        origin = view.mapToScene(QPointF())
        # Exclude the fading scrollbar and compare only the visible list.
        area = (round(origin.x()), round(origin.y()), int(view.width()) - 18, int(view.height()))
        samples = {}
        for reuse in (False, True, True, False):
            assert view.setProperty('reuseItems', reuse)
            for step in (12, 52):
                start = time.process_time()
                for frame, n in enumerate((*range(1, 121), *range(119, -1, -1))):
                    assert view.setProperty('contentY', n*step)
                    app.processEvents()
                    image = window.grabWindow()
                    assert not image.isNull() and view.property('contentY') == n*step
                    if frame in (39, 119, 199, 239):
                        visible = image.copy(*area)
                        assert samples.setdefault((step, frame), visible) == visible, (step, frame, reuse)
                print(reuse, step, round(1000*(time.process_time()-start), 1), flush=True)
        # Shift selection commits on release. Scroll the pressed delegate
        # out of the pool and back onto a different file before releasing.
        assert view.setProperty('reuseItems', True)
        point = (origin + QPointF(90, 65)).toPoint()
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
        assert browser.current.selection == {'Review 002.txt'}
        press = (origin + QPointF(90, 117)).toPoint()
        QTest.mousePress(window, Qt.LeftButton, Qt.ShiftModifier, press)
        for n in range(1, 51):
            assert view.setProperty('contentY', n * 52)
            app.processEvents()
            window.grabWindow()
        QTest.mouseRelease(window, Qt.LeftButton, Qt.ShiftModifier, press)
        assert browser.current.selection == {'Review 002.txt'}
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, press)
        assert browser.current.selection == {'Review 104.txt'}
        print('matching list pixels and held Shift selection passed')
    finally:
        if browser is not None:
            browser.shutdown()
            deadline = time.monotonic() + 5
            while not browser.closingReady and time.monotonic() < deadline:
                QTest.qWait(10)
            assert browser.closingReady
        windows.dispose()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        measure(Path(directory))
