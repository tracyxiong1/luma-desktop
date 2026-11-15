#!/usr/bin/env python3
"""Real Qt windows controlled through a test-only stdin command stream."""
import json
import os
from pathlib import Path
import sys

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QEvent, QObject, QSocketNotifier, QTimer, Qt
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget


class Probe(QObject):
    def __init__(self):
        super().__init__()
        self.windows = {}
        self.sequence = 0
        self.destination = Path(os.environ['LUMA_MODAL_LOG'])
        self.command_directory = os.environ.get('LUMA_MODAL_COMMAND_DIR')
        if self.command_directory:
            self.command_timer = QTimer(self)
            self.command_timer.timeout.connect(self.poll_command)
            self.command_timer.start(20)
        else:
            self.notifier = QSocketNotifier(0, QSocketNotifier.Read)
            self.notifier.activated.connect(self.command)
        app.installEventFilter(self)
        self.create('parent', None, False, [600, 400])

    def create(self, name, parent, modal, size):
        owner = self.windows[parent]['window'] if parent else None
        window = QDialog(owner) if parent else QWidget()
        window.setWindowFlag(Qt.FramelessWindowHint)
        window.setWindowTitle('Luma Modal ' + name)
        window.setWindowModality(Qt.WindowModal if modal else Qt.NonModal)
        window.resize(*size)
        layout = QVBoxLayout(window)
        layout.addWidget(QLabel(name))
        entry = QLineEdit()
        entry.setPlaceholderText('Input for ' + name)
        button = QPushButton('Count clicks')
        layout.addWidget(entry)
        layout.addWidget(button)
        layout.addStretch()
        self.windows[name] = {'window': window, 'entry': entry, 'button': button, 'clicks': 0}
        entry.textChanged.connect(self.save)
        button.clicked.connect(lambda: self.click(name))
        window.show()
        entry.setFocus()

    def click(self, name):
        self.windows[name]['clicks'] += 1
        self.save()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.WindowActivate, QEvent.WindowDeactivate, QEvent.Show, QEvent.Hide):
            QTimer.singleShot(0, self.save)
        return False

    def save(self, *_):
        data = {'sequence': self.sequence, 'windows': {}}
        for name, item in self.windows.items():
            window = item['window']
            data['windows'][name] = {'visible': window.isVisible(), 'active': window.isActiveWindow(),
                'text': item['entry'].text(), 'clicks': item['clicks'],
                'widgets': {key: [widget.x(), widget.y(), widget.width(), widget.height()]
                            for key, widget in item.items() if key in ('entry', 'button')}}
        temporary = self.destination.with_suffix('.tmp')
        temporary.write_text(json.dumps(data) + '\n')
        temporary.replace(self.destination)

    def command(self, *_):
        line = sys.stdin.readline()
        if not line:
            app.quit()
            return
        request = json.loads(line)
        self.execute(request)

    def poll_command(self):
        path = Path(self.command_directory)/'command.json'
        if path.exists():
            request = json.loads(path.read_text())
            if request['sequence'] > self.sequence:
                self.execute(request)

    def execute(self, request):
        name = request.get('name')
        if request['op'] == 'create':
            self.create(name, request.get('parent'), request.get('modal', False), request.get('size', [320, 180]))
        elif request['op'] == 'destroy':
            item = self.windows.pop(name)
            item['window'].close()
            item['window'].deleteLater()
        elif request['op'] == 'hide':
            self.windows[name]['window'].hide()
        elif request['op'] == 'show':
            self.windows[name]['window'].show()
        elif request['op'] == 'layout':
            window = self.windows[name]['window']
            {'maximize': window.showMaximized, 'normal': window.showNormal, 'fullscreen': window.showFullScreen}[request['mode']]()
        elif request['op'] == 'minimize':
            self.windows[name]['window'].showMinimized()
        elif request['op'] == 'parent':
            parent = self.windows[request['parent']]['window'].windowHandle() if request.get('parent') else None
            self.windows[name]['window'].windowHandle().setTransientParent(parent)
        elif request['op'] == 'quit':
            app.quit()
        else:
            raise ValueError(request)
        self.sequence = request['sequence']
        QTimer.singleShot(0, self.save)


app = QApplication([])
app.setDesktopFileName('org.luma.ModalProbe')
app.setQuitOnLastWindowClosed(False)
probe = Probe()
raise SystemExit(app.exec())
