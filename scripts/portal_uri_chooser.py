"""Display the applications offered by the original OpenURI request."""
import ctypes
import json
import os
from pathlib import Path
import sys

from filename_jump import find_name_prefix
from qt_runtime import preload_python_gui


def main():
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        return 2
    raw = sys.stdin.buffer.readline(262145)
    if len(raw) > 262144:
        return 2
    request = json.loads(raw)
    preload_python_gui()

    from PySide6.QtCore import QObject, QUrl, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from appearance import Appearance
    from output_observer import OutputObserver

    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Open Link')
    app.setDesktopFileName('org.luma.OpenLink')
    choices = request['choices']

    class Review(QObject):
        choice = None

        @Slot(str, int, bool, result=int)
        def findChoice(self, prefix, current, include_current):
            return find_name_prefix(choices, prefix, current, include_current)

        @Slot(int)
        def finish(self, index):
            self.choice = choices[index]['choice'] if 0 <= index < len(choices) else None
            app.quit()

    review, appearance = Review(), Appearance(app)
    outputs = OutputObserver(app)
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    context.setContextProperty('theme', appearance)
    context.setContextProperty('outputs', outputs)
    context.setContextProperty('review', review)
    context.setContextProperty('targetUri', request['uri'])
    context.setContextProperty('localFile', request['local_file'])
    context.setContextProperty('requestingApplication', request['app_id'])
    context.setContextProperty('applications', choices)
    context.setContextProperty('initialChoice', next((i for i, row in enumerate(choices)
                                                       if row['choice'] == request['last_choice']), 0))
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1]/'portal/OpenLink.qml')))
    if not engine.rootObjects():
        return 2
    outputs.show_fitted_window(engine.rootObjects()[0])
    status = app.exec()
    print(json.dumps(review.choice), flush=True)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
