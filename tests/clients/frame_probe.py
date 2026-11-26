"""Native animation fixture controlled only through its parent's stdin pipe."""
import json
import os
from pathlib import Path
import sys
import time

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QSocketNotifier, QTimer, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

app = QGuiApplication(sys.argv)
app.setDesktopFileName('org.luma.FrameProbe')
app.setApplicationName('Luma Frame Probe')
engine = QQmlApplicationEngine()
engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('RenderProbe.qml'))))
if not engine.rootObjects():
    raise SystemExit(1)
window = engine.rootObjects()[0]
if fixture_size := os.environ.get('LUMA_FRAME_FIXTURE_SIZE'):
    width, height = map(int, fixture_size.split('x'))
    window.resize(width, height)
timer = QTimer()
timer.setInterval(16)
sequence = 0
swaps = []


def step():
    global sequence
    sequence += 1
    window.setProperty('sequence', sequence)


def swapped():
    swaps.append({'sequence': sequence, 'monotonic_ns': time.monotonic_ns()})
    if len(swaps) > 8192:
        del swaps[:4096]


def command():
    value = os.read(sys.stdin.fileno(), 4096)
    if not value:
        app.quit()
        return
    for line in value.splitlines():
        if line == b'start':
            timer.start()
        elif line == b'stop':
            timer.stop()
        elif line == b'quit':
            app.quit()


timer.timeout.connect(step)
window.frameSwapped.connect(swapped)
notifier = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Read)
notifier.activated.connect(command)
status = app.exec()
Path(os.environ['LUMA_FRAME_FIXTURE_LOG']).write_text(json.dumps({'ticks': sequence, 'swaps': swaps}, indent=2) + '\n')
raise SystemExit(status)
