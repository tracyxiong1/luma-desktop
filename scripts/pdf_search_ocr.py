"""Recognize image-only PDF pages in the resource-limited extraction process."""
from contextlib import closing
import ctypes as C
from functools import partial
import math
import os
import re

from ocr_runtime import LIBRARIES, MODELS, verify
from pdf_search_extract import extract as extract_pdf


MAX_EDGE = 1680
GRAY_PIXELS = C.POINTER(C.c_ubyte)
HAN_SPACES = re.compile(r'(?<=[\u3400-\u4dbf\u4e00-\u9fff])[ \t]+(?=[\u3400-\u4dbf\u4e00-\u9fff])')


def tesseract(directory):
    libraries = directory/LIBRARIES
    for name in ('libarchive.so.13', 'libgif.so.7', 'liblept.so.5'):
        C.CDLL(str(libraries/name))
    api = C.CDLL(str(libraries/'libtesseract.so.5'))
    for name, result, arguments in (
        ('TessBaseAPICreate', C.c_void_p, ()),
        ('TessBaseAPIInit3', C.c_int, (C.c_void_p, C.c_char_p, C.c_char_p)),
        ('TessBaseAPISetImage', None, (C.c_void_p, GRAY_PIXELS, C.c_int, C.c_int, C.c_int, C.c_int)),
        ('TessBaseAPISetSourceResolution', None, (C.c_void_p, C.c_int)),
        ('TessBaseAPIGetUTF8Text', C.c_void_p, (C.c_void_p,)),
        ('TessDeleteText', None, (C.c_void_p,)),
        ('TessBaseAPIDelete', None, (C.c_void_p,)),
    ):
        function = getattr(api, name)
        function.restype, function.argtypes = result, arguments
    return api


def recognize(api, engine, pdfium, page):
    width, height = page.get_size()
    if any(not math.isfinite(edge) or edge <= 0 for edge in (width, height)):
        raise ValueError('Invalid PDF page size')
    scale = min(2.5, MAX_EDGE/max(width, height))
    with closing(page.render(scale=scale, force_bitmap_format=pdfium.raw.FPDFBitmap_Gray)) as bitmap:
        api.TessBaseAPISetImage(engine, C.cast(bitmap.buffer, GRAY_PIXELS), bitmap.width, bitmap.height,
                                1, bitmap.stride)
        api.TessBaseAPISetSourceResolution(engine, max(70, round(72*scale)))
        text = api.TessBaseAPIGetUTF8Text(engine)
        if not text:
            raise RuntimeError('OCR recognition failed')
        try:
            return HAN_SPACES.sub('', C.string_at(text).decode('utf-8')).encode('utf-8')
        finally:
            api.TessDeleteText(text)


def extract(data, max_text):
    directory, _ = verify()
    api = tesseract(directory)
    engine = api.TessBaseAPICreate()
    if not engine:
        return b'', True
    try:
        if api.TessBaseAPIInit3(engine, os.fsencode(directory/MODELS), b'eng+chi_sim'):
            return b'', True
        body, limited, _ = extract_pdf(data, max_text, recognize=partial(recognize, api, engine))
        return body, limited
    finally:
        api.TessBaseAPIDelete(engine)
