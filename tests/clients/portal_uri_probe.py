"""A real Wayland URI handler with an observable argument and window."""
import json
import hashlib
import os
from pathlib import Path
import sys
from urllib.parse import unquote_to_bytes, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from qt_runtime import preload_python_gui

preload_python_gui()
from PySide6.QtWidgets import QApplication, QLabel

identity, log, uri = sys.argv[1:]
app = QApplication([])
app.setDesktopFileName(identity)
evidence = dict(uri=uri, pid=os.getpid(), app_id=identity)
filename = None
if os.path.isabs(uri):
    filename = uri
else:
    parsed = urlsplit(uri)
    if parsed.scheme == 'file' and parsed.netloc in ('', 'localhost') and parsed.path.startswith('/'):
        filename = os.fsdecode(unquote_to_bytes(parsed.path))
if filename is not None:
    with open(filename, 'rb') as source:
        evidence['file_path'] = filename
        evidence['file_sha256'] = hashlib.file_digest(source, 'sha256').hexdigest()
window = QLabel('Opened an absolute URI')
window.setWindowTitle(identity)
window.resize(380, 180)
window.show()
with Path(log).open('a') as stream:
    stream.write(json.dumps(evidence)+'\n')
raise SystemExit(app.exec())
