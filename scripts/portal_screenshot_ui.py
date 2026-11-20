"""Show the one-shot screenshot consent window in the current Wayland session."""
import ctypes
import json
import os
from pathlib import Path
import sys

from qt_runtime import preload_python_gui


def main():
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        return 2
    request = json.loads(sys.stdin.buffer.readline(2048))
    preload_python_gui()

    from PySide6.QtCore import QObject, QUrl, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    import shiboken6
    from appearance import Appearance

    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Screenshot')
    app.setDesktopFileName('org.luma.ScreenshotConsent')

    class Review(QObject):
        allowed = False

        @Slot(bool)
        def finish(self, allowed):
            self.allowed = allowed
            app.quit()

    review = Review()
    appearance = Appearance(app)
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    context.setContextProperty('theme', appearance)
    context.setContextProperty('review', review)
    context.setContextProperty('requestingApplication', request['app_id'])
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1]/'portal/ScreenshotConsent.qml')))
    if not engine.rootObjects():
        return 2
    try:
        app.exec()
    finally:
        shiboken6.delete(engine)
    print('approved' if review.allowed else 'canceled', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
