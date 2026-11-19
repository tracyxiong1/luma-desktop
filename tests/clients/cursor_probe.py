"""Wayland cursor regions exercised by real pointer motion."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from qt_runtime import preload_python_gui

preload_python_gui()

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QCursor, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QWidget

app = QApplication(sys.argv)
app.setDesktopFileName('org.luma.CursorProbe')
window = QWidget()
window.setWindowTitle('Cursor Probe')
window.setFixedSize(400, 160)
layout = QHBoxLayout(window)
layout.setContentsMargins(0, 0, 0, 0)
layout.setSpacing(0)

bitmap = QPixmap(23, 17)
bitmap.fill(QColor('#db239d'))
for name, cursor in (
    ('Default', Qt.CursorShape.ArrowCursor),
    ('Wait', Qt.CursorShape.WaitCursor),
    ('Custom', QCursor(bitmap, 7, 9)),
    ('Hidden', Qt.CursorShape.BlankCursor),
):
    label = QLabel(name)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setFixedWidth(100)
    label.setCursor(cursor)
    layout.addWidget(label)

window.show()
sys.exit(app.exec())
