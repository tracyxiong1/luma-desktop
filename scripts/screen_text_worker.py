"""Recognize one sealed RGBA selection with the locked offline OCR runtime."""
import argparse
import ctypes
import os
from pathlib import Path
import resource
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from portal_screenshot import validate_frame


MAX_TEXT = 16 * 1024
MAX_EDGE = 2200
PSM_SPARSE_TEXT = 11


def recognize(fd, width, height, *, sparse=False):
    from PIL import Image, ImageOps
    from ocr_runtime import verify
    from pdf_search_ocr import open_engine, read_image, tesseract

    validate_frame(fd, width, height)
    with os.fdopen(fd, 'rb') as source:
        image = Image.frombytes('RGBA', (width, height), source.read())
    gray = ImageOps.grayscale(image.convert('RGB'))
    gray.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
    pixels = ctypes.create_string_buffer(gray.tobytes())
    bitmap = SimpleNamespace(buffer=pixels, width=gray.width, height=gray.height, stride=gray.width)
    runtime, _ = verify()
    api = tesseract(runtime)
    with open_engine(api, runtime, b'eng+chi_sim') as engine:
        if sparse:
            api.TessBaseAPISetPageSegMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
            api.TessBaseAPISetPageSegMode.restype = None
            api.TessBaseAPISetPageSegMode(engine, PSM_SPARSE_TEXT)
        body, _ = read_image(api, engine, bitmap, 120)
    text = ''.join(c for c in body.decode('utf-8') if c.isprintable() or c in '\n\t').strip()
    return text.encode('utf-8')[:MAX_TEXT].decode('utf-8', 'ignore')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fd', type=int)
    parser.add_argument('width', type=int)
    parser.add_argument('height', type=int)
    parser.add_argument('supervisor', type=int)
    parser.add_argument('--sparse', action='store_true')
    args = parser.parse_args()
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != args.supervisor:
        raise SystemExit(1)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    sys.stdout.buffer.write(recognize(args.fd, args.width, args.height, sparse=args.sparse).encode('utf-8'))


if __name__ == '__main__':
    main()
