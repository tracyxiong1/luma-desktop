"""Export the default Dock's 2x Canvas textures and verify synchronous first frames."""
import argparse
import math
import os
from base64 import b64decode
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtQml import QQmlComponent, QQmlExpression, qmlContext
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

ROOT = Path(__file__).resolve().parents[1]
ART = ROOT / 'shell/DockArtwork.qml'
GLYPHS = ('Files', 'Terminal', 'Settings', 'Notes', 'launcher', 'apps', 'windows',
          'desktops', 'top-menus', 'trash', 'full')


def open_tile(glyph, dark, cached, size=None, *, grid=False):
    view = QQuickView()
    view.setColor(Qt.transparent)
    if size is None:
        size = 53 if glyph in ('trash', 'full') else 48
    component = QQmlComponent(view.engine())
    url = QUrl.fromLocalFile(str(ART.with_name('DockIconProbe.qml')))
    component.setData(b"""
import QtQuick
Item {
    width: 80; height: 80
    required property string name
    required property bool darkMode
    required property bool cached
    required property bool grid
    required property int size
    DockArtwork {
        x: 12; y: 12
        width: parent.size; height: width
        glyph: parent.name
        dark: parent.darkMode
        usePrerendered: parent.cached
        fixedSizeTile: parent.grid
    }
}
""", url)
    root = component.createWithInitialProperties(dict(name=glyph, size=size, darkMode=dark, cached=cached, grid=grid))
    assert root, component.errors()
    view.setContent(url, component, root)
    view.show()
    return view


def render(glyph, dark, size=None):
    view = open_tile(glyph, dark, False, size)
    try:
        item = view.rootObject().childItems()[0]
        for _ in range(100):
            QTest.qWait(10)
            if item.property('ready'):
                # Export the backing image before the scene scales it down.
                canvas = next(child for child in item.childItems() if child.property('paintedOnce') is not None)
                expr = QQmlExpression(qmlContext(canvas), canvas, 'toDataURL()')
                data, undefined = expr.evaluate()
                assert not undefined and not expr.hasError(), expr.error()
                texture = QImage.fromData(b64decode(data.split(',', 1)[1]))
                assert not texture.isNull() and texture.pixelColor(texture.width()//2, texture.height()//2).alpha()
                return texture, view.grabWindow()
        raise RuntimeError(f'No Canvas texture for {glyph}')
    finally:
        view.close()


def check_monograms():
    # Monograms use name-derived colors and have no stored texture.
    for size in (36, 48):
        view = open_tile('monogram', False, True)
        try:
            root = view.rootObject()
            root.setProperty('size', size)
            tile = root.childItems()[0]
            scale = view.devicePixelRatio()
            for color in ('#315ac2', '#d0afff'):
                tile.setProperty('monogramColor', QColor(color))
                frames = []
                for variant in range(16):
                    tile.setProperty('monogramVariant', variant)
                    first = view.grabWindow()
                    assert tile.property('ready')
                    center = int((12 + size / 2) * scale)
                    assert first.pixelColor(center, center).alpha() == 255
                    assert first.pixelColor(int(12 * scale), int(12 * scale)).alpha() == 0
                    assert first not in frames, (scale, size, color, variant)
                    frames.append(first)
                    QTest.qWait(20)
                    assert first == view.grabWindow(), (scale, size, color, variant)
        finally:
            view.close()
    print('Monogram colors and folds match the first frame at 36 and 48 px')


def check_notes_rules():
    # Sample settled Canvas artwork at the actual fitted Dock sizes.
    for dark in (False, True):
        for size in (22, 26, 29, 32, 33, 37):
            view = open_tile('Notes', dark, True, size)
            try:
                QTest.qWait(60)
                frame = view.grabWindow()
                scale = view.devicePixelRatio()
                center = round((12 + size / 2) * scale)
                # A thin rule can cover adjacent rows on fractional outputs.
                start = round((12 + size * 0.41) * scale)
                end = round((12 + size * 0.85) * scale)
                values = [frame.pixelColor(center, y).green() for y in range(start, end)]
                ink = [v if dark else 255-v for v in values]
                lines = [i for i in range(1, len(ink)-1)
                         if ink[i] > ink[i-1] and ink[i] >= ink[i+1]
                         and ink[i] - min(ink[max(0, i-2):i]) >= 18]
                assert len(lines) == 3, (size, scale, dark, values)
                if scale == 1:
                    assert lines[1] - lines[0] == lines[2] - lines[1], (size, lines)
                    assert all(ink[i] - max(ink[i-1], ink[i+1]) >= 35 for i in lines), values
            finally:
                view.close()
    print('Notes shows three distinct rules in both schemes')


def check_compact_icons():
    # Include fitted desktop widths as well as both sides of detail changes.
    cases = [('launcher', n) for n in (24, 32, 36, 39)]
    cases.extend(('Terminal', n) for n in (20, 24, 25, 29, 32, 33, 35, 36, 37, 39))
    cases.extend(('Settings', n) for n in (24, 25, 29, 32, 33, 35, 36, 37, 39, 40, 41, 45))
    for dark in (False, True):
        for glyph, size in cases:
            view = open_tile(glyph, dark, True, size)
            try:
                first = view.grabWindow()
                tile = view.rootObject().childItems()[0]
                scale = view.devicePixelRatio()
                pixels = size * scale
                if glyph == 'launcher':
                    assert tile.property('compactGrid') == (pixels < 40), (size, scale)
                elif glyph == 'Terminal':
                    x = int((12 + size * 0.62) * scale)
                    y = int((12 + size * 40 / 64) * scale)
                    rows = [first.pixelColor(x, j).green() for j in range(y-4, y+5)]
                    assert sum(g > 200 for g in rows) == int(2 * scale + 0.5), (size, scale, rows)
                else:
                    expected = 32 if pixels < 36 else 36 if pixels < 40 else 44 if pixels < 46 else 48
                    assert tile.property('textureSize') == expected, (size, scale)
                    # Sample each tooth and gap around the intended optical center.
                    teeth = 12 if pixels < 36 else 16 if pixels < 46 else 20
                    axis = (12 + size / 2) * scale
                    radius = pixels * 20 / 64
                    ring = [first.pixelColor(int(axis + radius * math.sin(i * math.pi / teeth)),
                                             int(axis - radius * math.cos(i * math.pi / teeth))).green()
                            for i in range(2 * teeth)]
                    assert min(ring[::2]) > max(ring[1::2]) + 55, (size, scale, ring)
                center = int((12 + size / 2) * scale)
                assert first.pixelColor(center, center).alpha() == 255
                QTest.qWait(60)
                assert first == view.grabWindow(), (glyph, size, dark, 'changed after first frame')
            finally:
                view.close()


def check_grid_icons():
    for name in ('Files', 'Terminal', 'Settings', 'Notes'):
        view = open_tile(name, False, True, grid=True)
        try:
            tile = view.rootObject().childItems()[0]
            canvas = next(child for child in tile.childItems() if child.property('paintedOnce') is not None)
            for dark in (False, True):
                view.rootObject().setProperty('darkMode', dark)
                first = view.grabWindow()
                assert tile.property('ready') and tile.property('exactTexture')
                reference = render(name, dark)[1]
                QTest.qWait(60)
                assert first == view.grabWindow() and not canvas.property('paintedOnce'), (name, dark)
                # Native 2x artwork differs slightly from supersampled vector edges.
                error = sum(max(abs(a-b) for a, b in zip(first.pixelColor(x, y).getRgb(),
                                                         reference.pixelColor(x, y).getRgb()))
                            for x in range(24, 120) for y in range(24, 120)) / 96**2
                assert error < 3, (name, dark, error)
        finally:
            view.close()


def check_resize():
    live = open_tile('Files', False, False)
    cached = open_tile('Files', False, True)
    try:
        for name, size, dark in [('Files', 33, False), ('Files', 48, True), ('Terminal', 48, True),
                                 ('Terminal', 36, False), ('Terminal', 40, False), ('trash', 53, False), ('full', 53, False)]:
            for view in (live, cached):
                root = view.rootObject()
                root.setProperty('name', name)
                root.setProperty('size', size)
                root.setProperty('darkMode', dark)
            QTest.qWait(60)
            if name == 'Terminal' and size == 36:
                # At fractional and high DPR the live Canvas backs each logical
                # texel with extra pixels. Compare the resized tile to a fresh
                # compact texture, and keep the direct Canvas check at 1x.
                fresh = open_tile(name, dark, True, size)
                try:
                    assert cached.grabWindow() == fresh.grabWindow(), (name, size, dark)
                finally:
                    fresh.close()
                scale = cached.devicePixelRatio()
                if scale != 1:
                    actual, reference = cached.grabWindow(), live.grabWindow()
                    region = range(int(12 * scale), int((12 + size) * scale))
                    error = sum(max(abs(a-b) for a, b in zip(actual.pixelColor(x, y).getRgb(),
                                                             reference.pixelColor(x, y).getRgb()))
                                for x in region for y in region) / len(region)**2
                    assert error < 12, (name, scale, error)
                    continue
            assert cached.grabWindow() == live.grabWindow(), (name, size, dark)
    finally:
        cached.close()
        live.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    app = QGuiApplication([])
    if not args.check and app.devicePixelRatio() != 1:
        parser.error('export the default textures with QT_SCALE_FACTOR=1')
    if app.devicePixelRatio() == 1:
        for glyph, size, suffix in [('launcher', 32, 'compact'), ('Terminal', 36, 'compact'),
                                    ('Settings', 32, '32'),
                                    ('Settings', 36, '36'), ('Settings', 44, '44')]:
            for dark in (False, True):
                stem = f'dock-{glyph.lower()}-{suffix}'
                path = ROOT / 'ui/icons' / (stem + ('-dark' if dark else '') + '.png')
                image, _ = render(glyph, dark, size)
                if args.check:
                    assert image == QImage(str(path)).convertToFormat(image.format()), path
                else:
                    assert image.save(str(path)), path
                    print(path.name)
    for name in GLYPHS:
        light = None
        for dark in (False, True):
            image, reference = render(name, dark)
            if not dark:
                light = image
            suffix = '-dark' if dark and image != light else ''
            path = ROOT / 'ui/icons' / f'dock-{name.lower()}{suffix}.png'
            if args.check:
                if app.devicePixelRatio() == 1:
                    assert image == QImage(str(path)).convertToFormat(image.format()), path
                view = open_tile(name, dark, True)
                try:
                    first = view.grabWindow()
                    assert view.rootObject().childItems()[0].property('ready'), (name, dark)
                    if view.devicePixelRatio() == 1:
                        assert first == reference, (name, dark)
                    center = first.width() // 2
                    assert first.pixelColor(center, center).alpha() > 0, (name, dark)
                    QTest.qWait(50)
                    assert reference == view.grabWindow(), (name, dark, view.devicePixelRatio())
                finally:
                    view.close()
            elif not dark or suffix:
                assert image.save(str(path)), path
                print(path.name)
    if args.check:
        check_notes_rules()
        check_compact_icons()
        check_resize()
        if app.devicePixelRatio() == 2:
            check_grid_icons()
        check_monograms()
        print(f'{len(GLYPHS)} default Dock icons visible immediately and match the settled scene in both schemes')


if __name__ == '__main__':
    main()
