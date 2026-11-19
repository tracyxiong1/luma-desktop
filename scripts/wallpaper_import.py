"""Decode a selected local raster file in a bounded, supervised process."""
import ctypes
import json
import os
import resource
import stat
import sys

from application_content import current_identity

MAX_BYTES = 64 * 1024 * 1024
MAX_SIDE = 3200
FORMATS = {'png', 'jpeg', 'webp'}


def render(source, destination):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError('Choose a regular image file up to 64 MiB.')
        original = current_identity(info)
        data = stream.read(MAX_BYTES + 1)
        if (len(data) > MAX_BYTES or current_identity(os.fstat(stream.fileno())) != original
                or current_identity(os.stat(source)) != original):
            raise ValueError('The image changed while it was read. Choose it again.')

    from qt_runtime import preload_python_gui
    preload_python_gui()
    from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice
    from PySide6.QtGui import QImageReader
    from raster_image import decode_raster

    app = QCoreApplication([])
    probe = QBuffer()
    probe.setData(QByteArray(data[:4096]))
    probe.open(QIODevice.ReadOnly)
    format_name = bytes(QImageReader.imageFormat(probe)).decode()
    if format_name not in FORMATS:
        raise ValueError('Choose a supported PNG, JPEG or WebP image.')
    image, _, _ = decode_raster(data, MAX_SIDE, MAX_SIDE, format_name)
    output = QBuffer()
    output.open(QIODevice.WriteOnly)
    if not image.save(output, 'PNG') or output.size() > MAX_BYTES:
        raise ValueError('The desktop image could not be saved within its size limit.')
    flags = os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(destination, flags), 'wb') as stream:
        stream.write(bytes(output.data()))
        stream.flush()
        os.fsync(stream.fileno())


def main():
    parent, source, destination = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_AS, (1536 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return 1
    try:
        render(source, destination)
        result = {'ok': True}
    except OSError:
        result = {'ok': False, 'message': 'The image could not be imported.'}
    except ValueError as error:
        result = {'ok': False, 'message': str(error)}
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
