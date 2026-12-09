"""Two Qt windows with distinct, mutable content buffers."""
import json
import os
from pathlib import Path
import sys

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication, QWidget


PALETTES = (('#d52c4a', '#e87d38'), ('#2e73c5', '#209f7f'), ('#7f3ac2', '#d6b43e'))


class Tile(QWidget):
    def __init__(self, index, parent=None):
        super().__init__(parent, (Qt.Dialog if parent else Qt.Window) | Qt.FramelessWindowHint)
        self.setWindowTitle(f'Thumbnail probe {index}')
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.resize(420-62*index, 246-36*index)
        self.palette_index = index

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.windowHandle().startSystemMove()

    def wheelEvent(self, event):
        with (directory/'wheel.jsonl').open('a') as stream:
            stream.write(json.dumps({'vertical': event.angleDelta().y()})+'\n')
        event.accept()

    def closeEvent(self, event):
        mode = directory/'overview-close-mode'
        if mode.is_file():
            refused = mode.read_text() == 'refuse'
            with (directory/'overview-close-events.jsonl').open('a') as stream:
                print(json.dumps(dict(window=self.windowTitle(), refused=refused)), file=stream)
            if refused:
                event.ignore()
                return
        super().closeEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            center = self.width()//2
            left, right = PALETTES[self.palette_index]
            painter.fillRect(0, 0, center, self.height(), QColor(left))
            painter.fillRect(center, 0, self.width()-center, self.height(), QColor(right))
            painter.fillRect(0, 0, center, self.height()//4, QColor('#2c2b24'))


defer_map = '--defer-map' in sys.argv
app = QApplication([arg for arg in sys.argv if arg != '--defer-map'])
app.setDesktopFileName('org.luma.DockThumbnailProbe')
app.setQuitOnLastWindowClosed(False)
directory = Path(os.environ['LUMA_APPLICATION_STATE_DIR'])
windows = [Tile(0), Tile(1)]
if not defer_map:
    for window in windows:
        window.show()
seen = 0
children = {}


def update():
    global seen
    try:
        command = json.loads((directory/'command.json').read_text())
    except (OSError, ValueError):
        return
    if command['sequence'] <= seen:
        return
    seen = command['sequence']
    window = windows[command['window']]
    if command['operation'] == 'paint':
        window.palette_index = command['palette']
        window.update()
    elif command['operation'] == 'close':
        window.close()
    elif command['operation'] == 'show':
        window.show()
    elif command['operation'] == 'maximize':
        window.showMaximized()
    elif command['operation'] == 'open-root':
        new_window = Tile(2)
        windows.append(new_window)
        new_window.show()
    elif command['operation'] == 'open-child':
        child = Tile(2, window)
        child.setWindowTitle('Overview modal child')
        child.setWindowModality(Qt.WindowModal)
        child.winId()  # Create the platform window before publishing the relationship.
        child.windowHandle().setTransientParent(window.windowHandle())
        children[command['window']] = child
        child.show()
    elif command['operation'] == 'close-child':
        children.pop(command['window']).close()
    elif command['operation'] == 'quit':
        app.quit()
    (directory/'processed').write_text(str(seen))


timer = QTimer()
timer.timeout.connect(update)
timer.start(30)
raise SystemExit(app.exec())
