"""Native deterministic rendering fixture, not a desktop application."""
import json
import os
from pathlib import Path
import sys
import time

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QObject, QSocketNotifier, QTimer, QUrl, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine


class Timing(QObject):
    def __init__(self, path):
        super().__init__()
        self.path = Path(path)
        self.samples = {}
        self.pressed_ns = None
        self.pipe = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Type.Read, self)
        self.pipe.activated.connect(self.snapshot)

    @Slot(int)
    def key(self, sequence):
        self.samples[sequence] = {'key_ns': time.monotonic_ns()}

    @Slot()
    def physicalPress(self):
        self.pressed_ns = time.monotonic_ns()

    @Slot(int)
    def pointer(self, sequence):
        sample = {'pointer_ns': time.monotonic_ns()}
        if self.pressed_ns is not None:
            sample['pressed_ns'] = self.pressed_ns
            self.pressed_ns = None
        self.samples[sequence] = sample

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


workload = sys.argv[1:] == ['--background-load']
motion = sys.argv[1:] == ['--continuous-motion']
release_latency = sys.argv[1:] == ['--pointer-release-latency']
pointer_latency = release_latency or sys.argv[1:] == ['--pointer-latency']
app = QGuiApplication(sys.argv[:1] if workload or motion or pointer_latency else sys.argv)
app.setDesktopFileName('org.luma.LatencyLoad' if workload else 'org.luma.RenderProbe')
app.setApplicationName('Luma Latency Load' if workload else 'Luma Render Probe')
engine = QQmlApplicationEngine()
timing_path = os.environ.get('LUMA_RENDER_PROBE_TIMING')
timing = Timing(timing_path) if timing_path else None
engine.rootContext().setContextProperty('probeTiming', timing)
if motion:
    engine.setInitialProperties({'continuousMotion': True})
if pointer_latency:
    engine.setInitialProperties({'pointerLatency': True, 'releaseLatency': release_latency})
engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('LatencyLoad.qml' if workload else 'RenderProbe.qml'))))
if not engine.rootObjects():
    raise SystemExit(1)
if workload:
    windows = engine.rootObjects()[0].property('motionWindows').toVariant()
    tick = QTimer()
    tick.setInterval(33)

    def animate():
        for window in windows:
            window.setProperty('sequence', window.property('sequence') + 1)
        sequence = windows[0].property('sequence')
        if sequence % 60 == 0:
            print(sequence, [window.property('lastSwap') for window in windows], flush=True)

    tick.timeout.connect(animate)
    tick.start()
raise SystemExit(app.exec())
