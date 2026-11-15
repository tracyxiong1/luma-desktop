#!/usr/bin/env python3
"""Real mapped Qt client with ordinary unrelated window-title updates."""
import json
import os
from pathlib import Path

import qt_bootstrap
qt_bootstrap.prepare_python_qt()
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLabel

app = QApplication([])
app.setDesktopFileName('org.luma.TitleUpdates')
label = QLabel('Background window updates')
label.resize(280, 100)
count = 0


def update():
    global count
    count += 1
    label.setWindowTitle('Background update ' + str(count))
    destination = Path(os.environ['LUMA_TITLE_UPDATES_LOG'])
    temporary = destination.with_suffix('.tmp')
    temporary.write_text(json.dumps(dict(pid=os.getpid(), count=count)))
    temporary.replace(destination)


update()
label.show()
timer = QTimer()
timer.setInterval(35)
timer.timeout.connect(update)
timer.start()
raise SystemExit(app.exec())
