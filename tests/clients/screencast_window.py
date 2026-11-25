"""Paint an opaque, independently changing Wayland surface for ScreenCast checks."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from qt_runtime import preload_python_gui

preload_python_gui()
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QRasterWindow

app_id, title, color_path, close_path = sys.argv[1:]
color_file, close_file = Path(color_path), Path(close_path)
maximize_file = close_file.with_suffix('.maximize')


class Scene(QRasterWindow):
    shortcut_count = 0

    def paintEvent(self, _event):
        with QPainter(self) as painter:
            painter.fillRect(0, 0, self.width(), self.height(), QColor(color_file.read_text().strip()))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F7 and event.modifiers() == Qt.KeyboardModifier.MetaModifier:
            self.shortcut_count += 1
            close_file.with_suffix('.shortcut').write_text(str(self.shortcut_count))
        super().keyPressEvent(event)


app = QGuiApplication([])
app.setDesktopFileName(app_id)
scene = Scene()
scene.setFlags(Qt.WindowType.FramelessWindowHint)
scene.setTitle(title)
scene.resize(420, 240)
scene.show()


def refresh():
    if close_file.exists():
        scene.close()
    elif maximize_file.exists() and scene.windowState() != Qt.WindowState.WindowMaximized:
        scene.showMaximized()
    else:
        scene.update()


timer = QTimer()
timer.timeout.connect(refresh)
timer.start(35)
raise SystemExit(app.exec())
