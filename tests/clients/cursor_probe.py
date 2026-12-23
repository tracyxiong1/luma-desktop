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
layout = QHBoxLayout(window)
layout.setContentsMargins(0, 0, 0, 0)
layout.setSpacing(0)

bitmap = QPixmap(23, 17)
bitmap.fill(QColor('#db239d'))
regions = [('Default', Qt.CursorShape.ArrowCursor), ('Wait', Qt.CursorShape.WaitCursor)]
if '--named' in sys.argv:
    regions.extend([('Text', Qt.CursorShape.IBeamCursor),
                    ('Link', Qt.CursorShape.PointingHandCursor),
                    ('Resize', Qt.CursorShape.SizeHorCursor)])
regions.extend([('Custom', QCursor(bitmap, 7, 9)), ('Hidden', Qt.CursorShape.BlankCursor)])
window.setFixedSize(100 * len(regions), 160)
for name, cursor in regions:
    label = QLabel(name)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setFixedWidth(100)
    label.setCursor(cursor)
    layout.addWidget(label)

window.show()
sys.exit(app.exec())
