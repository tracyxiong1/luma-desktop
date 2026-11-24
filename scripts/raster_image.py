"""Bounded raster decoding shared by Files previews and wallpaper imports."""
from struct import unpack_from
from zlib import crc32


# QTransform's 2×2 matrices for EXIF orientations 1 through 8.
EXIF_MATRICES = ((1, 0, 0, 1), (-1, 0, 0, 1), (-1, 0, 0, -1), (1, 0, 0, -1),
                 (0, 1, 1, 0), (0, 1, -1, 0), (0, -1, -1, 0), (0, -1, 1, 0))


def _png_exif(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    offset = 8
    while offset + 12 <= len(data):
        length, kind = unpack_from('>I4s', data, offset)
        end = offset + 8 + length
        if end + 4 > len(data) or kind in (b'IDAT', b'IEND'):
            break
        if kind == b'eXIf':
            payload = memoryview(data)[offset + 8:end]
            if crc32(payload, crc32(kind)) == unpack_from('>I', data, end)[0]:
                return payload
            break
        offset = end + 4
    return None


def _webp_exif(data):
    if data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        return None
    limit = 8 + unpack_from('<I', data, 4)[0]
    if limit > len(data):
        return None
    offset = 12
    while offset + 8 <= limit:
        kind, length = unpack_from('<4sI', data, offset)
        end = offset + 8 + length
        next_chunk = end + (length & 1)
        if next_chunk > limit:
            break
        if kind == b'EXIF':
            return memoryview(data)[offset + 8:end]
        offset = next_chunk
    return None


def exif_orientation(data, format_name):
    """Read the primary EXIF orientation without decoding any pixel data."""
    if format_name == 'png':
        payload = _png_exif(data)
    elif format_name == 'webp':
        payload = _webp_exif(data)
    else:
        return 1
    if payload is None:
        return 1
    if payload[:6] == b'Exif\0\0':
        payload = payload[6:]
    if len(payload) < 8:
        return 1
    header = payload[:4]
    if header == b'II\x2a\0':
        endian = '<'
    elif header == b'MM\0\x2a':
        endian = '>'
    else:
        return 1
    directory = unpack_from(endian + 'I', payload, 4)[0]
    if not 8 <= directory <= len(payload) - 2:
        return 1
    entries = unpack_from(endian + 'H', payload, directory)[0]
    first = directory + 2
    end = first + 12 * entries
    if end > len(payload):
        return 1
    for entry in range(first, end, 12):
        tag, field_type, count = unpack_from(endian + 'HHI', payload, entry)
        if (tag, field_type, count) == (274, 3, 1):  # Orientation, SHORT, one value.
            orientation = unpack_from(endian + 'H', payload, entry + 8)[0]
            return orientation if 1 <= orientation <= 8 else 1
    return 1


def decode_raster(data, width, height, format_name, *, original_size=False):
    image, size, animated, _ = _decode_raster(data, width, height, format_name, original_size, None)
    return image, size, animated


def decode_tiff_page(data, width, height, page, *, original_size=False):
    image, size, _, pages = _decode_raster(data, width, height, 'tiff', original_size, page)
    return image, size, pages


def _decode_raster(data, width, height, format_name, original_size, page):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
    from PySide6.QtGui import QImageIOHandler, QImageReader, QTransform

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, QByteArray(format_name.encode()))
    try:
        reader.setAutoTransform(True)
        QImageReader.setAllocationLimit(128)
        pages = 0
        if page is not None:
            pages = reader.imageCount()
            if not 0 <= page < pages or (page and not reader.jumpToImage(page)):
                raise ValueError('This TIFF page is outside the document or could not be read.')
        source_size = reader.size()
        if source_size.width() <= 0 or source_size.height() <= 0:
            raise ValueError('This image has invalid dimensions.')
        if source_size.width() * source_size.height() > 64 * 1024 * 1024:
            raise ValueError('This image exceeds the 64 megapixel limit.')
        transformation = reader.transformation()
        orientation = 1 if transformation else exif_orientation(data, format_name)
        # Read in stored-pixel coordinates, then orient to the requested bounds.
        rotate_90 = QImageIOHandler.Transformation.TransformationRotate90
        swap_axes = bool(transformation & rotate_90) or orientation >= 5
        size = source_size.transposed() if swap_axes else source_size
        if not original_size and (size.width() > width or size.height() > height):
            fit = size.scaled(QSize(width, height), Qt.KeepAspectRatio)
            reader.setScaledSize(fit.transposed() if swap_axes else fit)
        image = reader.read()
        if image.isNull():
            raise ValueError('This image could not be decoded: ' + reader.errorString())
        if orientation != 1:
            image = image.transformed(QTransform(*EXIF_MATRICES[orientation - 1], 0, 0))
        if not original_size and (image.width() > width or image.height() > height):
            image = image.scaled(width, height, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        animated = page is None and reader.supportsAnimation() and reader.canRead()
        return image, size, animated, pages
    finally:
        # The TIFF handler still accesses the caller-owned device during destruction.
        del reader
