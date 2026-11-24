"""Bounded raster decoding shared by Files previews and wallpaper imports."""


def decode_raster(data, width, height, format_name, *, original_size=False):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
    from PySide6.QtGui import QImageIOHandler, QImageReader

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, QByteArray(format_name.encode()))
    try:
        reader.setAutoTransform(True)
        QImageReader.setAllocationLimit(128)
        source_size = reader.size()
        if source_size.width() <= 0 or source_size.height() <= 0:
            raise ValueError('This image has invalid dimensions.')
        if source_size.width() * source_size.height() > 64 * 1024 * 1024:
            raise ValueError('This image exceeds the 64 megapixel limit.')
        # The decoder scales stored pixels before applying the orientation tag.
        swap_axes = bool(reader.transformation() & QImageIOHandler.Transformation.TransformationRotate90)
        size = source_size.transposed() if swap_axes else source_size
        if not original_size and (size.width() > width or size.height() > height):
            fit = size.scaled(QSize(width, height), Qt.KeepAspectRatio)
            reader.setScaledSize(fit.transposed() if swap_axes else fit)
        image = reader.read()
        if image.isNull():
            raise ValueError('This image could not be decoded: ' + reader.errorString())
        if not original_size and (image.width() > width or image.height() > height):
            image = image.scaled(width, height, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        return image, size, reader.supportsAnimation() and reader.canRead()
    finally:
        # The TIFF handler still accesses the caller-owned device during destruction.
        del reader
