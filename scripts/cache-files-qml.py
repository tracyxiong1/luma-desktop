"""Compile Files into this preview's Qt cache without constructing a window."""
import os
from pathlib import Path
import sys

from qt_runtime import preload_python_gui


def main():
    os.nice(10)
    preload_python_gui()
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine

    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Files')
    engine = QQmlEngine()
    source = Path(__file__).resolve().parents[1]/'files/Files.qml'
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(source)))
    if not component.isReady():
        raise SystemExit(component.errorString() or 'Files QML is not ready')


if __name__ == '__main__':
    main()
