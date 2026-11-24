"""Bounded raster decoding shared by Files previews and wallpaper imports."""


def raster_reader(data, width, height, format_name, *, original_size=False):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
    from PySide6.QtGui import QImageReader

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, QByteArray(format_name.encode()))
    reader.setAutoTransform(True)
    QImageReader.setAllocationLimit(128)
    size = reader.size()
    if size.width() <= 0 or size.height() <= 0:
        raise ValueError('This image has invalid dimensions.')
    if size.width() * size.height() > 64 * 1024 * 1024:
        raise ValueError('This image exceeds the 64 megapixel limit.')
    if not original_size and (size.width() > width or size.height() > height):
        reader.setScaledSize(size.scaled(QSize(width, height), Qt.KeepAspectRatio))
    return reader, buffer, size


def read_raster_frame(reader, width, height, *, original_size=False):
    from PySide6.QtCore import Qt

    image = reader.read()
    if image.isNull():
        raise ValueError('This image could not be decoded: ' + reader.errorString())
    if not original_size and (image.width() > width or image.height() > height):
        image = image.scaled(width, height, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return image


def decode_raster(data, width, height, format_name, *, original_size=False):
    reader, buffer, size = raster_reader(data, width, height, format_name, original_size=original_size)
    image = read_raster_frame(reader, width, height, original_size=original_size)
    return image, size, reader.supportsAnimation() and reader.canRead()
