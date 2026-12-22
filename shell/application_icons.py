"""Resolve desktop entry icons at the pixel size requested by Qt Quick."""
import base64
import binascii
import os
from pathlib import Path
import stat

from PySide6.QtCore import QBuffer, QIODevice, QSize, QStandardPaths, Qt
from PySide6.QtGui import QIcon, QImage, QImageReader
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
        if image is None:
            return QImage()
        if size is not None:
            size.setWidth(image.width())
            size.setHeight(image.height())
        return image
