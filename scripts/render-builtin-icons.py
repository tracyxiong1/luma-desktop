"""Export the built-in desktop entry icons from the Dock's own Qt Quick scene."""
import argparse
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software', QT_SCALE_FACTOR='1')

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

ROOT = Path(__file__).resolve().parents[1]


def render(name, size=128, dark=False):
    view = QQuickView()
    view.setColor(Qt.transparent)
    view.setInitialProperties(dict(glyph=name, width=size, height=size, dark=dark, usePrerendered=False))
    view.setSource(QUrl.fromLocalFile(str(ROOT / 'shell/DockArtwork.qml')))
    item = view.rootObject()
    if not item:
        raise RuntimeError(view.errors())
    view.show()
    try:
        for _ in range(100):
            QTest.qWait(10)
            if item.property('ready'):
                image = view.grabWindow()
                if (image.width() == image.height() == size and image.pixelColor(size // 2, size // 2).alpha() == 255
                        and image.pixelColor(0, 0).alpha() <= 4):
                    return image.convertToFormat(QImage.Format_RGBA8888)
        raise RuntimeError(f'{name} did not render')
    finally:
        view.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    app = QGuiApplication([])
    for name in ('Files', 'Terminal', 'Settings', 'Notes'):
        path = ROOT / 'ui/icons' / (name.lower() + '.png')
        image = render(name)
        if args.check:
            if image != QImage(str(path)).convertToFormat(image.format()):
                raise SystemExit(f'Stale artwork: {path}')
        elif not image.save(str(path)):
            raise SystemExit(f'Could not write {path}')
        print(path.name)
    if args.check:
        for dark in (False, True):
            for size in range(20, 40):
                icon = render('Terminal', size, dark)
                center = round(size * 40 / 64)
                levels = [icon.pixelColor(center, y).green() for y in range(center-2, center+2)]
                if not any(min(a, b) >= 235 for a, b in zip(levels, levels[1:])):
                    raise SystemExit(f'Blurred terminal cursor: {size=} {dark=} {levels=}')
        print('Terminal cursor, 20–39px, light and dark')


if __name__ == '__main__':
    main()
