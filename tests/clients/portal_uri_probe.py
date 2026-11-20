"""A real Wayland URI handler with an observable argument and window."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from qt_runtime import preload_python_gui

preload_python_gui()
from PySide6.QtWidgets import QApplication, QLabel

identity, log, uri = sys.argv[1:]
app = QApplication([])
app.setDesktopFileName(identity)
window = QLabel('Opened an absolute URI')
window.setWindowTitle(identity)
window.resize(380, 180)
window.show()
with Path(log).open('a') as stream:
    stream.write(json.dumps(dict(uri=uri, pid=os.getpid(), app_id=identity))+'\n')
raise SystemExit(app.exec())
