#!/usr/bin/env python3
"""Build the shared PNGs for Qt Quick and the file search provider."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

UI = Path(__file__).resolve().parents[1] / 'ui'


def render(name):
    source = UI / 'artwork' / f'{name}.svg'
    renderer = QSvgRenderer(str(source))
    if not renderer.isValid():
        raise ValueError(source)
    image = QImage(512, 512, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    with QPainter(image) as painter:
        renderer.render(painter)
    target = UI / 'icons' / f'{name}.png'
    if not image.scaled(128, 128, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).save(str(target)):
        raise OSError(target)


if __name__ == '__main__':
    for icon in ('folder', 'document'):
        render(icon)
