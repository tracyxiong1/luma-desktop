#!/usr/bin/env python3
"""Owned Qt application fixture with delayed windows and a no-window lifetime."""
import argparse
import json
import os
from pathlib import Path
import sys
import subprocess

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

parser = argparse.ArgumentParser()
parser.add_argument('--delay-ms', type=int, default=0)
parser.add_argument('--no-window', action='store_true')
parser.add_argument('--exit-after-ms', type=int, default=0)
parser.add_argument('--exit-code', type=int, default=0)
args, literal_arguments = parser.parse_known_args()
application = QApplication(sys.argv)
application.setDesktopFileName('org.luma.LauncherProbe')
application.setApplicationName('Launcher Probe')
application.setQuitOnLastWindowClosed(False)
directory = Path(os.environ['LUMA_APPLICATION_STATE_DIR'])
windows, shortcuts, children = [], [], []
sequence = 0


def record():
    state = dict(pid=os.getpid(), instance=os.environ.get('LUMA_APPLICATION_INSTANCE'),
                 argv=literal_arguments, command_sequence=sequence,
                 control_token_present='LUMA_CONTROL_TOKEN' in os.environ,
                 runtime=os.environ.get('XDG_RUNTIME_DIR'), wayland_display=os.environ.get('WAYLAND_DISPLAY'),
                 data_home=os.environ.get('XDG_DATA_HOME'), config_home=os.environ.get('XDG_CONFIG_HOME'),
                 state_home=os.environ.get('XDG_STATE_HOME'), bus=os.environ.get('DBUS_SESSION_BUS_ADDRESS'),
                 children=[dict(pid=process.pid, directory=str(path), exit_code=process.poll()) for process,path in children],
                 windows=[dict(index=index, visible=window.isVisible(), text=window.text.text())
                          for index, window in enumerate(windows)])
    temporary = directory/'probe.json.tmp'
    temporary.write_text(json.dumps(state, ensure_ascii=False))
    temporary.replace(directory/'probe.json')


def new_window():
    index = len(windows)
    window = QWidget()
    window.setWindowTitle(f'Luma Launcher Probe {index}')
    window.resize(480, 300)
    layout = QVBoxLayout(window)
    layout.addWidget(QLabel('Application launch and lifetime validation'))
    text = QLineEdit()
    text.setPlaceholderText('Type here')
    window.text = text
    layout.addWidget(text)
    for label, callback in [('New window', new_window), ('Hide this window', lambda: window.hide()), ('Exit application', lambda: application.exit(0))]:
        button = QPushButton(label)
        button.clicked.connect(callback)
        layout.addWidget(button)
    for sequence_text, callback in [('Ctrl+n', new_window), ('Ctrl+w', lambda: window.hide()), ('Ctrl+q', lambda: application.exit(0))]:
        shortcut = QShortcut(QKeySequence(sequence_text), window)
        shortcut.activated.connect(callback)
        shortcuts.append(shortcut)
    text.textChanged.connect(record)
    windows.append(window)
    window.show()
    text.setFocus()
    record()


def tick():
    global sequence
    path = directory/'command.json'
    if path.exists():
        command = json.loads(path.read_text())
        if command['sequence'] > sequence:
            sequence = command['sequence']
            if command['command'] == 'show':
                if windows:
                    windows[0].show(); windows[0].raise_(); windows[0].activateWindow()
                else:
                    new_window()
            elif command['command'] == 'title':
                windows[command.get('index', 0)].setWindowTitle(command['title'])
            elif command['command'] == 'layout':
                window = windows[command.get('index', 0)]
                {'normal': window.showNormal, 'maximize': window.showMaximized,
                 'fullscreen': window.showFullScreen, 'minimize': window.showMinimized}[command['layout']]()
            elif command['command'] == 'new_window':
                new_window()
            elif command['command'] == 'hide_window':
                windows[command['index']].hide()
            elif command['command'] == 'hide_windows':
                for index in command['indices']:
                    windows[index].hide()
            elif command['command'] == 'destroy_windows':
                for window in windows:
                    window.hide()
                    window.destroy()
            elif command['command'] == 'spawn_child':
                path = directory / f'child-{len(children)}'
                path.mkdir()
                child_env = dict(os.environ, LUMA_APPLICATION_STATE_DIR=str(path))
                process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--no-window'], env=child_env)
                children.append((process, path))
            elif command['command'] == 'exit':
                application.exit(command.get('code', 0))
    record()


record()
timer = QTimer()
timer.timeout.connect(tick)
timer.start(100)
if not args.no_window:
    QTimer.singleShot(args.delay_ms, new_window)
if args.exit_after_ms:
    QTimer.singleShot(args.exit_after_ms, lambda: application.exit(args.exit_code))
try:
    code = application.exec()
finally:
    for process, _path in children:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
sys.exit(code)
