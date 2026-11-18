"""Native deterministic rendering fixture, not a desktop application."""
import json
import os
from pathlib import Path
import sys
import time

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QObject, QSocketNotifier, QUrl, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine


class Timing(QObject):
    def __init__(self, path):
        super().__init__()
        self.path = Path(path)
        self.samples = {}
        self.pipe = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Type.Read, self)
        self.pipe.activated.connect(self.snapshot)

    @Slot(int)
    def key(self, sequence):
        self.samples[sequence] = {'key_ns': time.monotonic_ns()}

    @Slot(int)
    def frame(self, sequence):
        sample = self.samples.get(sequence)
        if sample is not None and 'frame_swapped_ns' not in sample:
            sample['frame_swapped_ns'] = time.monotonic_ns()

    def snapshot(self):
        # Publish from the GUI thread between cases, after measured inputs.
        if not os.read(sys.stdin.fileno(), 4096):
            self.pipe.setEnabled(False)
            return
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.samples) + '\n')
        temporary.replace(self.path)


app = QGuiApplication(sys.argv)
app.setDesktopFileName('org.luma.RenderProbe')
app.setApplicationName('Luma Render Probe')
engine = QQmlApplicationEngine()
timing_path = os.environ.get('LUMA_RENDER_PROBE_TIMING')
timing = Timing(timing_path) if timing_path else None
engine.rootContext().setContextProperty('probeTiming', timing)
engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('RenderProbe.qml'))))
if not engine.rootObjects():
    raise SystemExit(1)
raise SystemExit(app.exec())
