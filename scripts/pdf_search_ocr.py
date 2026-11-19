"""Recognize image-only PDFs in the resource-limited extraction process."""
from contextlib import closing
import ctypes as C
import math
import os
import re

from ocr_runtime import LIBRARIES, MODELS, verify
from pdf_search_extract import MAX_SCAN_PAGES, has_image, load_pdfium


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


def recognize(pdfium, page, api, engine):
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
    pdfium = load_pdfium()
    directory, _ = verify()
    with pdfium.PdfDocument(data) as document:
        if pdfium.raw.FPDF_GetSecurityHandlerRevision(document) != -1:
            return b'', False
        if len(document) > MAX_SCAN_PAGES:
            return b'', True
        api = tesseract(directory)
        engine = api.TessBaseAPICreate()
        if not engine:
            return b'', True
        try:
            if api.TessBaseAPIInit3(engine, os.fsencode(directory/MODELS), b'eng+chi_sim'):
                return b'', True
            body = bytearray()
            for index in range(len(document)):
                with closing(document[index]) as page:
                    if not has_image(pdfium, page):
                        continue
                    block = recognize(pdfium, page, api, engine)
                    if len(body) + len(block) + 1 > max_text:
                        return b'', True
                    body.extend(block)
                    body.extend(b'\n')
            return body, False
        finally:
            api.TessBaseAPIDelete(engine)
