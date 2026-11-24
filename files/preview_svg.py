"""Render self-contained SVG files in the isolated preview worker."""
import base64
import binascii
import gzip
import io
import zlib


SVG_FORMATS = {'svg', 'svgz'}
MAX_SVG_BYTES = 8 * 1024 * 1024
_SVG_NAMESPACE = 'http://www.w3.org/2000/svg'
_RASTER_DATA = {f'data:image/{media};base64': media for media in ('png', 'jpeg', 'webp', 'gif')}


def _check_embedded_image(reference):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImageReader
    from raster_image import decode_raster

    header, separator, encoded = reference.partition(',')
    expected = _RASTER_DATA.get(header)
    if not separator or not expected:
        raise ValueError('SVG images must use embedded PNG, JPEG, WebP or GIF data.')
    try:
        data = base64.b64decode(''.join(encoded.split()), validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('The SVG contains invalid embedded image data.') from None
    # Qt SVG selects the decoder from the bytes, independently of the declared MIME type.
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    if bytes(QImageReader.imageFormat(buffer)) != expected.encode():
        raise ValueError('The SVG embedded image does not match its raster format.')
    decode_raster(data, 0, 0, expected, original_size=True)


def _check_svg(data):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QXmlStreamReader

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    xml = QXmlStreamReader(buffer)
    root_seen = False
    while not xml.atEnd():
        token = xml.readNext()
        if token in (QXmlStreamReader.DTD, QXmlStreamReader.ProcessingInstruction,
                     QXmlStreamReader.EntityReference):
            raise ValueError('SVG previews cannot use document types, entities or processing instructions.')
        if token != QXmlStreamReader.StartElement:
            continue
        name = xml.name()
        if not root_seen:
            if name != 'svg' or xml.namespaceUri() not in ('', _SVG_NAMESPACE):
                raise ValueError('This file does not contain an SVG document.')
            root_seen = True
        for attribute in xml.attributes():
            if attribute.name() != 'href':
                continue
            reference = attribute.value().strip()
            if name == 'image':
                _check_embedded_image(reference)
            elif not reference.startswith('#'):
                raise ValueError('SVG previews cannot use references outside the document.')
    if xml.hasError() or not root_seen:
        raise ValueError('This SVG document is malformed.')


def decode_svg(data, width, height, format_name, *, original_size=False):
    from PySide6.QtCore import QByteArray, QRectF, QSize, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer, QtSvg

    if format_name == 'svgz':
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                data = compressed.read(MAX_SVG_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            raise ValueError('This compressed SVG could not be read.') from None
    if len(data) > MAX_SVG_BYTES:
        raise ValueError('This SVG exceeds the 8 MiB document limit.')
    _check_svg(data)

    renderer = QSvgRenderer()
    renderer.setOptions(QtSvg.DisableAnimations)
    if not renderer.load(QByteArray(data)):
        raise ValueError('This SVG could not be rendered.')
    size = renderer.defaultSize()
    if size.width() < 1 or size.height() < 1:
        raise ValueError('This SVG has invalid dimensions.')
    if size.width() * size.height() > 64 * 1024 * 1024:
        raise ValueError('This SVG exceeds the 64 megapixel limit.')
    output = size if original_size else size.scaled(QSize(width, height), Qt.KeepAspectRatio)
    image = QImage(max(1, output.width()), max(1, output.height()), QImage.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise ValueError('The SVG preview could not allocate its image.')
    image.fill(Qt.transparent)
    painter = QPainter(image)
    try:
        renderer.render(painter, QRectF(image.rect()))
    finally:
        painter.end()
    return image, size
