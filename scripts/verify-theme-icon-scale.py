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
    from PIL import Image, ImageDraw
    from PySide6.QtCore import QSize, QUrl
    from PySide6.QtQuick import QQuickView
    from PySide6.QtGui import QGuiApplication, QIcon
    sys.path.insert(0, str(ROOT/'shell'))
    from application_icons import ApplicationIcons, PROVIDER, icon_url

    app = QGuiApplication([])
    assert app.devicePixelRatio() == scale
    requests = []

    class ObservedIcons(ApplicationIcons):
        def requestImage(self, key, size, requested):
            requests.append(QSize(requested))
            return super().requestImage(key, size, requested)

    provider = ObservedIcons()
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

    # Exercise the QML binding and the window's own DPR conversion together.
    view = QQuickView()
    view.engine().addImageProvider(PROVIDER, provider)
    view.setSource(QUrl.fromLocalFile(str(ROOT/'ui/Luma/PlatformIcon.qml')))
    view.show()
    app.processEvents()
    tile = view.rootObject()
    assert tile is not None, view.errors()
    for logical in (24, 36, 48):
        tile.setProperty('source', QUrl())
        view.resize(logical, logical)
        tile.setSize(QSize(logical, logical))
        requests.clear()
        tile.setProperty('source', QUrl(icon_url('luma-scale-test')))
        app.processEvents()
        edge = round(logical * scale)
        print(f'QML {scale}x {logical}: {requests}')
        assert requests == [QSize(edge, edge)], (logical, scale, requests)
    # Local files do not use the theme provider. Check both paths with the
    # same physical one-pixel stripes at launcher size.
    path = Path(os.environ['XDG_DATA_HOME'])/'lines.png'
    edge = round(48 * scale)
    lines = Image.new('RGB', (edge, edge))
    for x in range(1, edge, 2):
        lines.paste('white', (x, 0, x+1, edge))
    lines.save(path)
    for url in (QUrl.fromLocalFile(str(path)), QUrl(icon_url(str(path)))):
        tile.setProperty('source', url)
        app.processEvents()
        frame = view.grabWindow()
        assert frame.size() == QSize(edge, edge), frame.size()
        values = [frame.pixelColor(x, edge//2).green() for x in range(edge)]
        contrast = min(abs(a-b) for a, b in zip(values, values[1:]))
        print(f'{scale}x {url.scheme()} stripe contrast {contrast}')
        assert contrast > 240, values
    # A circle receives a plate only in the two tile variants. Padded
    # rounded squares and opaque custom icons keep their own backgrounds.
    for shape in ('circle', 'padded', 'badge', 'portrait', 'landscape', 'rounded', 'opaque'):
        file = path.with_name(shape + '.png')
        icon = Image.new('RGBA', (edge, edge), 'red' if shape == 'opaque' else None)
        draw = ImageDraw.Draw(icon)
        if shape == 'circle':
            draw.ellipse((0, 0, edge - 1, edge - 1), fill='red')
        if shape in ('padded', 'badge'):
            pad = edge // 10
            draw.ellipse((pad, pad, edge-1-pad, edge-1-pad), fill='red')
            if shape == 'badge':
                draw.rectangle((edge-4, 0, edge-1, 3), fill='blue')
        if shape in ('portrait', 'landscape'):
            # Some theme files use a square canvas around a document icon.
            pad = round(edge * .09)
            dx, dy = (pad, 0) if shape == 'portrait' else (0, pad)
            draw.rectangle((dx, dy, edge - 1 - dx, edge - 1 - dy), fill='red')
        if shape == 'rounded':
            pad = edge // 10
            draw.rounded_rectangle((pad, pad, edge - 1 - pad, edge - 1 - pad),
                                   radius=edge // 6, fill='red')
            draw.rectangle((edge // 2, edge // 2 - 1, edge - 1, edge // 2 + 1), fill='red')
        icon.save(file)
        original = file.read_bytes()
        key = icon_url(str(file)).rsplit('/', 1)[1]
        variants = [provider.requestImage(prefix + key, QSize(), QSize(edge, edge))
                    for prefix in ('', 'tile-light/', 'tile-dark/')]
        plain, light, dark = variants
        assert all(i.size() == QSize(edge, edge) for i in variants)
        if shape in ('padded', 'badge'):
            for framed in (light, dark):
                span = sum(framed.pixelColor(x, edge//2).green() < 10 and
                           framed.pixelColor(x, edge//2).red() > 240 for x in range(edge))
                print(shape, edge, span, flush=True)
                if shape == 'padded':
                    assert span >= edge*.75-1, (shape, edge, span)
                else:
                    assert span < edge*.7
                    assert any(framed.pixelColor(x,y).blue() > framed.pixelColor(x,y).red()+100
                               for x in range(3*edge//4,edge) for y in range(edge//4))
        elif shape in ('circle', 'portrait', 'landscape'):
            x, y = (edge//12, edge//2) if shape == 'landscape' else (edge//2, edge//12)
            assert plain.pixelColor(x, y).red() == 255
            assert light.pixelColor(x, y).green() > 220
            assert dark.pixelColor(x, y).green() < 100
            for i in (light, dark):
                assert i.pixelColor(0, 0).alpha() == 0
                assert i.pixelColor(edge//2, edge//2).name() == '#ff0000'
        else:
            assert plain == light == dark, (shape, scale)
        assert file.read_bytes() == original
    # A rectangular logo exported with or without an unused alpha channel
    # must occupy the same area inside a Dock or launcher tile.
    for w, h in ((edge, edge//2), (edge//2, edge)):
        tiles = {}
        for mode in ('RGB', 'RGBA'):
            file = path.with_name(f'logo-{w}-{h}-{mode}.png')
            Image.new(mode, (w, h), 'red').save(file)
            original = file.read_bytes()
            key = icon_url(str(file)).rsplit('/', 1)[1]
            plain = provider.requestImage(key, QSize(), QSize(edge, edge))
            assert plain.size() == QSize(w, h)
            for style in ('tile-light/', 'tile-dark/'):
                tile = provider.requestImage(style + key, QSize(), QSize(edge, edge))
                assert tile.size() == QSize(edge, edge), (mode, w, h, tile.size())
                assert tile.pixelColor(0, 0).alpha() == 0
                assert tile.pixelColor(edge//2, edge//2).name() == '#ff0000'
                def red(x, y):
                    return tile.pixelColor(x, y).name() == '#ff0000'
                width = sum(red(i, edge//2) for i in range(edge))
                height = sum(red(edge//2, i) for i in range(edge))
                assert abs(width-w*50/64) <= 2 and abs(height-h*50/64) <= 2, (width, height)
                if mode == 'RGB':
                    tiles[style] = tile
                else:
                    assert tile == tiles[style]
            assert file.read_bytes() == original
    view.close()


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
        for scale in (1, 1.25, 1.5, 2):
            env = dict(os.environ, QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software', QT_SCALE_FACTOR=str(scale),
                       XDG_DATA_HOME=home)
            subprocess.run([sys.executable, '-B', __file__, str(scale)], env=env, check=True)


if __name__ == '__main__':
    if len(sys.argv) == 1:
        main()
    else:
        check(float(sys.argv[1]))
