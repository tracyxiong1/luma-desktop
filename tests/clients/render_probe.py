"""Native deterministic rendering fixture, not a desktop application."""
from pathlib import Path
import sys

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

app = QGuiApplication(sys.argv)
app.setDesktopFileName('org.luma.RenderProbe')
app.setApplicationName('Luma Render Probe')
engine = QQmlApplicationEngine()
engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('RenderProbe.qml'))))
if not engine.rootObjects():
    raise SystemExit(1)
raise SystemExit(app.exec())
