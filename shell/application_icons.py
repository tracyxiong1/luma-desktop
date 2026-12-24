"""Resolve desktop entry icons at the pixel size requested by Qt Quick."""
import base64
import binascii
import os
from pathlib import Path
import stat

from PySide6.QtCore import QBuffer, QIODevice, QRectF, QSize, QStandardPaths, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QImageReader, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtQuick import QQuickImageProvider

PROVIDER = 'application-icons'
FALLBACK = Path(__file__).resolve().parents[1]/'ui/icons/application.png'
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_DIMENSION = 4096
# A magnified large Dock tile needs 71 logical pixels at up to 2x.
MAX_ICON_PIXELS = 160


BUILTIN_ARTWORK = {
    (f'org.luma.{name}.desktop', str(FALLBACK.with_name(name.lower()+'.png'))): name
    for name in ('Files', 'Notes', 'Terminal', 'Settings')
}


def icon_url(value):
    key = base64.urlsafe_b64encode(value.encode()).decode().rstrip('=')
    return f'image://{PROVIDER}/{key or "_"}'


def image_file(path, requested):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
        with os.fdopen(fd, 'rb') as file:
            metadata = os.fstat(file.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_SOURCE_BYTES:
                return None
            data = file.read(MAX_SOURCE_BYTES + 1)
            if len(data) > MAX_SOURCE_BYTES:
                return None
    except OSError:
        return None

    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    original = reader.size()
    if original.isEmpty() or max(original.width(), original.height()) > MAX_DIMENSION:
        return None
    reader.setScaledSize(original.scaled(requested, Qt.AspectRatioMode.KeepAspectRatio))
    return reader.read()


def application_tile(image, edge, dark):
    """Frame standalone artwork once at decode time, never during hover."""
    if edge < 24:
        return image
    # A supplied rounded square already fills the inner diagonals. Ignore
    # low-alpha shadows and leave opaque custom tiles at their native size.
    w, h = image.width(), image.height()
    if min(w, h) >= .9 * max(w, h):
        # A rectangular logo needs the same plate whether or not its
        # file format carries an alpha channel. Only skip opaque squares.
        if not image.hasAlphaChannel():
            return image
        # Measure the existing padding at the four edge midpoints before
        # probing corners. A padded square should not get a second frame.
        # Ignore one protruding detail such as a badge on the right edge.
        edge_size = min(w, h)
        limit = edge_size // 5 + 1

        def padding(x, y, dx, dy):
            return next((i for i in range(limit)
                         if image.pixelColor(x + i * dx, y + i * dy).alpha() >= 192), limit)

        # Use the middle pair to tolerate a single badge or cutout. Two
        # recessed sides indicate rectangular artwork on a square canvas.
        _, inset, opposite, _ = sorted((
            padding(0, h // 2, 1, 0), padding(w - 1, h // 2, -1, 0),
            padding(w // 2, 0, 0, 1), padding(w // 2, h - 1, 0, -1)))
        corner = inset + round((edge_size - 2 * inset) * .1)
        if opposite - inset <= round(edge_size * .05) and all(
                image.pixelColor(x, y).alpha() >= 192
                for x in (corner, w - 1 - corner) for y in (corner, h - 1 - corner)):
            return image

    # Some theme canvases already reserve a margin. Remove only common
    # fully transparent rings, keeping off-centre badges and faint shadows.
    # Cap the adjustment so intentionally small symbols stay small.
    if image.hasAlphaChannel():
        alpha = image.convertToFormat(QImage.Format_Alpha8)
        stride = alpha.bytesPerLine()
        data = alpha.constBits()
        margin = 0
        for i in range(min(w, h) // 10):
            bottom = (h-1-i)*stride
            if (any(data[i*stride:i*stride+w]) or any(data[bottom:bottom+w])
                    or any(data[i::stride]) or any(data[w-1-i::stride])):
                break
            margin += 1
        if margin:
            w, h = w-2*margin, h-2*margin
            image = image.copy(margin, margin, w, h)

    tile = QImage(edge, edge, QImage.Format_ARGB32_Premultiplied)
    tile.fill(Qt.transparent)
    path = QPainterPath()
    path.moveTo(25, 2)
    path.lineTo(39, 2)
    path.cubicTo(56, 2, 62, 8, 62, 25)
    path.lineTo(62, 39)
    path.cubicTo(62, 56, 56, 62, 39, 62)
    path.lineTo(25, 62)
    path.cubicTo(8, 62, 2, 56, 2, 39)
    path.lineTo(2, 25)
    path.cubicTo(2, 8, 8, 2, 25, 2)
    path.closeSubpath()
    face = QLinearGradient(0, 2, 0, 62)
    face.setColorAt(0, QColor('#484e5b' if dark else '#ffffff'))
    face.setColorAt(1, QColor('#191e29' if dark else '#e1e7ef'))
    with QPainter(tile) as painter:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.scale(edge / 64, edge / 64)
        painter.fillPath(path.translated(0, 2), QColor('#65061123'))
        painter.fillPath(path, face)
        painter.strokePath(path, QPen(QColor('#62ffffff' if dark else '#26061123'), 1))
        ratio = 50 / max(w, h)
        width, height = w * ratio, h * ratio
        painter.drawImage(QRectF(32 - width / 2, 32 - height / 2, width, height), image)
    return tile


class ApplicationIcons(QQuickImageProvider):
    def __init__(self):
        super().__init__(QQuickImageProvider.Image)
        directories = QStandardPaths.standardLocations(QStandardPaths.StandardLocation.GenericDataLocation)
        icons = [str(Path(directory)/'icons') for directory in directories]
        QIcon.setThemeSearchPaths(list(dict.fromkeys([*QIcon.themeSearchPaths(), *icons, str(Path.home()/'.icons')])))
        pixmaps = [str(Path(directory)/'pixmaps') for directory in directories]
        QIcon.setFallbackSearchPaths(list(dict.fromkeys([*QIcon.fallbackSearchPaths(), *pixmaps])))
        if not QIcon.themeName():
            QIcon.setThemeName('hicolor')

    def requestImage(self, key, size, requested):
        style, _, name = key.partition('/')
        tiled = style in ('tile-light', 'tile-dark') and bool(name)
        if tiled:
            key = name
        dimensions = QSize(min(requested.width(), MAX_ICON_PIXELS), min(requested.height(), MAX_ICON_PIXELS))
        if dimensions.isEmpty():
            dimensions = QSize(24, 24)
        try:
            value = base64.urlsafe_b64decode(key + '=' * (-len(key) % 4)).decode()
        except (binascii.Error, UnicodeError):
            value = ''
        if value.startswith('/') and len(value.encode()) <= 4096 and value.isprintable():
            image = image_file(value, dimensions)
        elif value and '/' not in value and '\\' not in value and ':' not in value and value.isprintable():
            # Qt Quick passes physical pixels to this provider. Applying the screen
            # scale again can select a smaller theme variant on HiDPI outputs.
            image = QIcon.fromTheme(value).pixmap(dimensions, 1.0).toImage()
        else:
            image = None
        if image is None or image.isNull():
            image = image_file(FALLBACK, dimensions)
        elif tiled:
            image = application_tile(image, min(dimensions.width(), dimensions.height()), style == 'tile-dark')
        if image is None:
            return QImage()
        if size is not None:
            size.setWidth(image.width())
            size.setHeight(image.height())
        return image
