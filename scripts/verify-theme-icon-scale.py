#!/usr/bin/env python3
"""Check the physical icon sizes supplied to Qt Quick on scaled screens."""
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def check(scale):
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QGuiApplication, QIcon
    sys.path.insert(0, str(ROOT/'shell'))
    from application_icons import ApplicationIcons, icon_url

    app = QGuiApplication([])
    assert app.devicePixelRatio() == scale
    provider = ApplicationIcons()
    QIcon.setThemeName('luma-proof')
    key = icon_url('luma-scale-test').rsplit('/', 1)[1]
    for logical in (24, 36, 48, 60, 71):
        pixels = math.ceil(logical * scale)
        requested = QSize(pixels, pixels)
        size = QSize()
        image = provider.requestImage(key, size, requested)
        assert size == requested == image.size(), (scale, pixels, image.size())
        assert image.devicePixelRatio() == 1, image.devicePixelRatio()
        color = image.pixelColor(pixels//2, pixels//2)
        assert color.green() == color.blue() == 0, color
        variant = color.red()
        assert variant >= pixels, (scale, pixels, variant)
        print(f'{scale}x {logical} -> {pixels}px from {variant}px')
    assert provider.requestImage(key, QSize(), QSize(512, 512)).size() == QSize(160, 160)


def main():
    from PIL import Image
    with tempfile.TemporaryDirectory() as home:
        theme = Path(home)/'icons/luma-proof'
        sections = {}
        for edge in (24, 32, 48, 64, 128, 192):
            directory = f'{edge}x{edge}/apps'
            (theme/directory).mkdir(parents=True)
            sections[directory] = f'[{directory}]\nSize={edge}\nType=Fixed\nContext=Applications\n'
            Image.new('RGB', (edge, edge), (edge, 0, 0)).save(theme/directory/'luma-scale-test.png')
        (theme/'index.theme').write_text('[Icon Theme]\nName=luma-proof\nDirectories=' +
                                         ','.join(sections) + '\n' + '\n'.join(sections.values()))
        for scale in (1, 1.5, 2):
            env = dict(os.environ, QT_QPA_PLATFORM='offscreen', QT_SCALE_FACTOR=str(scale),
                       XDG_DATA_HOME=home)
            subprocess.run([sys.executable, '-B', __file__, str(scale)], env=env, check=True)


if __name__ == '__main__':
    if len(sys.argv) == 1:
        main()
    else:
        check(float(sys.argv[1]))
