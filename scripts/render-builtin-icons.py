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


def render(name):
    view = QQuickView()
    view.setColor(Qt.transparent)
    view.setInitialProperties(dict(glyph=name, width=128, height=128))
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
                if (image.width() == image.height() == 128 and image.pixelColor(64, 64).alpha() == 255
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


if __name__ == '__main__':
    main()
