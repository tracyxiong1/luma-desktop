"""A Qt Widgets menu exported by the stock QMenuBar and QAction APIs."""
import os
from pathlib import Path
import sys
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QApplication, QLineEdit, QMainWindow


def main():
    app = QApplication(sys.argv)
    app.setDesktopFileName('org.luma.QtMenuProbe')
    window = QMainWindow()
    window.setWindowTitle('Qt Widgets Menu Probe')
    window.resize(440, 260)
    entry = QLineEdit(placeholderText='Qt Widgets menu')
    entry.setAccessibleName('Probe input')
    window.setCentralWidget(entry)
    menubar = window.menuBar()
    if '--local' in sys.argv:
        menubar.setNativeMenuBar(False)
    tools = menubar.addMenu('&Tools')
    grid = tools.addAction('Show grid')
    grid.setShortcut(QKeySequence('Ctrl+Shift+M'))
    grid.setCheckable(True)
    details = tools.addMenu('Details')
    finish = details.addAction('Finish sample')
    finish.setShortcut(QKeySequence('Ctrl+K, Ctrl+L'))
    finish.setEnabled(False)
    recent = tools.addMenu('Recent')
    delayed = tools.addMenu('Delayed')
    rebuild = tools.addMenu('Rebuild')
    locked = tools.addMenu('Locked tools')
    locked.menuAction().setEnabled(False)
    counter = 0

    def toggle(checked):
        window.setWindowTitle('Qt grid ' + ('on' if checked else 'off'))
        grid.setShortcut(QKeySequence('Ctrl+Alt+M' if checked else 'Ctrl+Shift+M'))
        finish.setEnabled(checked)

    def complete():
        nonlocal counter
        counter += 1
        window.setWindowTitle(f'Qt finished {counter}')

    grid.toggled.connect(toggle)
    finish.triggered.connect(complete)
    window.show()
    entry.setFocus()
    path = Path(os.environ['LUMA_QT_MENU_TEST_DIR'])
    (path/'widget-state').write_text(f'{menubar.isNativeMenuBar()} {menubar.isVisible()}\n')
    entry.textChanged.connect(lambda text: (path/'input').write_text(text))

    def populate_recent():
        if recent.isEmpty():
            recent.addAction('Open recent').triggered.connect(complete)

    def populate_delayed():
        if delayed.isEmpty():
            (path/'preparing').touch()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and not (path/'finish-preparation').exists():
                if os.environ.get('QT_LINUX_ACCESSIBILITY_ALWAYS_ON') == '1':
                    app.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
                time.sleep(.01)
            delayed.addAction('Open delayed').triggered.connect(complete)

    recent.aboutToShow.connect(populate_recent)
    delayed.aboutToShow.connect(populate_delayed)
    locked.addAction('Locked command').triggered.connect(complete)
    locked.aboutToShow.connect(lambda: (path/'locked-prepared').touch())

    def rebuild_parent():
        if rebuild.isEmpty():
            tools.insertAction(grid, QAction('New sibling', tools))
            rebuild.addAction('Rebuilt action').triggered.connect(complete)

    rebuild.aboutToShow.connect(rebuild_parent)

    def change_layout():
        command = path/'change-layout'
        if command.is_file():
            command.unlink()
            details.removeAction(finish)
            details.addAction('Replacement sample').triggered.connect(complete)
        for enabled, command in ((False, path/'disable-details'), (True, path/'enable-details')):
            if command.is_file():
                command.unlink()
                details.menuAction().setEnabled(enabled)

    timer = QTimer(window, interval=30)
    timer.timeout.connect(change_layout)
    timer.start()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
