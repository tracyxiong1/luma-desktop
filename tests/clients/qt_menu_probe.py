"""A Qt Widgets menu exported by the stock QMenuBar and QAction APIs."""
import os
from pathlib import Path
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow


def main():
    app = QApplication(sys.argv)
    app.setDesktopFileName('org.luma.QtMenuProbe')
    window = QMainWindow()
    window.setWindowTitle('Qt Widgets Menu Probe')
    window.resize(440, 260)
    window.setCentralWidget(QLabel('Qt Widgets menu'))
    menubar = window.menuBar()
    if '--local' in sys.argv:
        menubar.setNativeMenuBar(False)
    tools = menubar.addMenu('&Tools')
    grid = tools.addAction('Show grid')
    grid.setCheckable(True)
    details = tools.addMenu('Details')
    finish = details.addAction('Finish sample')
    finish.setEnabled(False)
    counter = 0

    def toggle(checked):
        window.setWindowTitle('Qt grid ' + ('on' if checked else 'off'))
        finish.setEnabled(checked)

    def complete():
        nonlocal counter
        counter += 1
        window.setWindowTitle(f'Qt finished {counter}')

    grid.toggled.connect(toggle)
    finish.triggered.connect(complete)
    window.show()
    path = Path(os.environ['LUMA_QT_MENU_TEST_DIR'])
    (path/'widget-state').write_text(f'{menubar.isNativeMenuBar()} {menubar.isVisible()}\n')

    def change_layout():
        command = path/'change-layout'
        if command.is_file():
            command.unlink()
            details.removeAction(finish)
            details.addAction('Replacement sample').triggered.connect(complete)

    timer = QTimer(window, interval=30)
    timer.timeout.connect(change_layout)
    timer.start()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
