"""Bound PNG transfers without decoding images or persisting their contents."""
import struct
import zlib

MAX_BYTES = 4 * 1024 * 1024
MAX_SIDE = 4096
MAX_PIXELS = 12_000_000
SIGNATURE = b'\x89PNG\r\n\x1a\n'
BIT_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}


def check_png(data):
    if not data.startswith(SIGNATURE) or len(data) < 45:
        return False
    view = memoryview(data)
    offset = len(SIGNATURE)
    pixels = False
    # Cover framing and CRCs with bounded work. Decoding belongs to the
    # browser or desktop app that explicitly accepts the clipboard offer.
    for index in range(4096):
        if offset + 12 > len(view):
            return False
        size, kind = struct.unpack_from('>I4s', view, offset)
        content = offset + 8
        end = content + size
        if end + 4 > len(view) or zlib.crc32(view[offset+4:end]) != struct.unpack_from('>I', view, end)[0]:
            return False
        if index == 0:
            if kind != b'IHDR' or size != 13:
                return False
            width, height, depth, color, compression, filtering, interlace = struct.unpack_from('>IIBBBBB', view, content)
            if (not 0 < width <= MAX_SIDE or not 0 < height <= MAX_SIDE or width*height > MAX_PIXELS
                    or depth not in BIT_DEPTHS.get(color, ()) or compression or filtering or interlace not in (0, 1)):
                return False
        elif kind in (b'IHDR', b'acTL', b'fcTL', b'fdAT'):
            return False
        elif kind == b'IDAT':
            pixels |= size > 0
        elif kind == b'IEND':
            return pixels and size == 0 and end + 4 == len(view)
        offset = end + 4
    return False
