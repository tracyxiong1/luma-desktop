"""Display the applications offered by the original OpenURI request."""
import ctypes
import json
import os
from pathlib import Path
import socket
import sys

from filename_jump import find_name_prefix
from qt_runtime import preload_python_gui


def main():
    # Luma draws the title bar and resize frame inside the window.
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        return 2
    raw = sys.stdin.buffer.readline(262145)
    if len(raw) > 262144:
        return 2
    request = json.loads(raw)
    preload_python_gui()

    from PySide6.QtCore import QObject, Property, QSocketNotifier, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from appearance import Appearance
    from output_observer import OutputObserver

    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Open Link')
    app.setDesktopFileName('org.luma.OpenLink')
    updates = socket.socket(fileno=int(os.environ.pop('LUMA_CHOOSER_UPDATE_FD')))
    updates.setblocking(False)

    class Review(QObject):
        offerChanged = Signal()
        offer = request
        choice = None

        @Property(int, notify=offerChanged)
        def generation(self):
            return self.offer['generation']

        @Slot(result='QVariantList')
        def rows(self):
            return self.offer['choices']

        @Slot()
        def updateOffer(self):
            try:
                packet = updates.recv(262145)
            except BlockingIOError:
                return
            if not packet or len(packet) > 262144:
                app.exit(2)
                return
            offer = json.loads(packet)
            if offer['generation'] > self.generation:
                self.offer = offer
                self.offerChanged.emit()

        @Slot(str, int, bool, result=int)
        def findChoice(self, prefix, current, include_current):
            return find_name_prefix(self.offer['choices'], prefix, current, include_current)

        @Slot(int)
        def finish(self, index):
            choices = self.offer['choices']
            self.choice = choices[index]['choice'] if 0 <= index < len(choices) else None
            app.quit()

    review, appearance = Review(), Appearance(app)
    notifier = QSocketNotifier(updates.fileno(), QSocketNotifier.Type.Read, review)
    notifier.activated.connect(review.updateOffer)
    outputs = OutputObserver(app)
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    context.setContextProperty('theme', appearance)
    context.setContextProperty('outputs', outputs)
    context.setContextProperty('review', review)
    context.setContextProperty('targetUri', request['uri'])
    context.setContextProperty('localFile', request['local_file'])
    context.setContextProperty('requestingApplication', request['app_id'])
    context.setContextProperty('initialChoice', next((i for i, row in enumerate(request['choices'])
                                                       if row['choice'] == request['last_choice']), 0))
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1]/'portal/OpenLink.qml')))
    if not engine.rootObjects():
        return 2
    outputs.show_fitted_window(engine.rootObjects()[0])
    status = app.exec()
    notifier.setEnabled(False)
    updates.close()
    print(json.dumps(dict(choice=review.choice, generation=review.generation)), flush=True)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
