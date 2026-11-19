"""Recognize PDF image text in the resource-limited extraction process."""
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


def mask_text(pdfium, page, bitmap):
    """Keep displayed occlusion intact while masking searchable glyphs."""
    device = bitmap.get_posconv(page)
    with closing(page.get_textpage()) as text:
        for index in range(text.count_chars()):
            codepoint = pdfium.raw.FPDFText_GetUnicode(text, index)
            if not 0 < codepoint <= 0x10ffff or chr(codepoint).isspace():
                continue
            try:
                left, bottom, right, top = text.get_charbox(index)
            except pdfium.PdfiumError:
                continue
            if not all(math.isfinite(value) for value in (left, bottom, right, top)):
                continue
            x0, y0 = device.to_bitmap(left, bottom)
            x1, y1 = device.to_bitmap(right, top)
            xmin, xmax = max(0, min(x0, x1)-2), min(bitmap.width, max(x0, x1)+2)
            ymin, ymax = max(0, min(y0, y1)-2), min(bitmap.height, max(y0, y1)+2)
            if xmin < xmax and ymin < ymax:
                bitmap.fill_rect((255, 255, 255, 255), xmin, ymin, xmax-xmin, ymax-ymin)


def recognize(api, engine, pdfium, page, mixed):
    width, height = page.get_size()
    if any(not math.isfinite(edge) or edge <= 0 for edge in (width, height)):
        raise ValueError('Invalid PDF page size')
    scale = min(2.5, MAX_EDGE/max(width, height))
    with closing(page.render(scale=scale, force_bitmap_format=pdfium.raw.FPDFBitmap_Gray)) as bitmap:
        if mixed:
            mask_text(pdfium, page, bitmap)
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
