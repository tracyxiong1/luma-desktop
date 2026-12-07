"""Recognize PDF image text in the resource-limited extraction process."""
from contextlib import ExitStack, closing, contextmanager
import ctypes as C
from functools import partial
import math
import os
import re

from ocr_runtime import LIBRARIES, MODELS, has_orientation, verify
from pdf_search_extract import extract as extract_pdf


MAX_EDGE = 1680
TEXT_CONFIDENCE = 80
ORIENTATION_CONFIDENCE = 15.0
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
        ('TessBaseAPIMeanTextConf', C.c_int, (C.c_void_p,)),
        ('TessBaseAPIDetectOrientationScript', C.c_int,
         (C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_float), C.POINTER(C.c_char_p), C.POINTER(C.c_float))),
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


@contextmanager
def image(page, pdfium, mixed, scale, rotation=0):
    with closing(page.render(scale=scale, rotation=rotation, force_bitmap_format=pdfium.raw.FPDFBitmap_Gray)) as bitmap:
        if mixed:
            mask_text(pdfium, page, bitmap)
        yield bitmap


def set_image(api, engine, bitmap, dpi):
    api.TessBaseAPISetImage(engine, C.cast(bitmap.buffer, GRAY_PIXELS), bitmap.width, bitmap.height, 1, bitmap.stride)
    api.TessBaseAPISetSourceResolution(engine, dpi)


def read_image(api, engine, bitmap, dpi):
    set_image(api, engine, bitmap, dpi)
    text = api.TessBaseAPIGetUTF8Text(engine)
    if not text:
        raise RuntimeError('OCR recognition failed')
    try:
        body = HAN_SPACES.sub('', C.string_at(text).decode('utf-8')).encode('utf-8')
        return body, api.TessBaseAPIMeanTextConf(engine)
    finally:
        api.TessDeleteText(text)


@contextmanager
def open_engine(api, directory, language):
    engine = api.TessBaseAPICreate()
    if not engine:
        raise RuntimeError('OCR engine could not be created')
    try:
        if api.TessBaseAPIInit3(engine, os.fsencode(directory/MODELS), language):
            raise RuntimeError('OCR language data could not be loaded')
        yield engine
    finally:
        api.TessBaseAPIDelete(engine)


def detect_correction(api, detector, bitmap, dpi):
    set_image(api, detector, bitmap, dpi)
    rotation, confidence = C.c_int(), C.c_float()
    script, script_confidence = C.c_char_p(), C.c_float()
    if (api.TessBaseAPIDetectOrientationScript(
            detector, C.byref(rotation), C.byref(confidence), C.byref(script), C.byref(script_confidence))
            and confidence.value >= ORIENTATION_CONFIDENCE and rotation.value in (0, 90, 180, 270)):
        return (-rotation.value) % 360
    return None


def recognize(api, engine, detector, pdfium, page, mixed, *, rotation=0):
    width, height = page.get_size()
    if any(not math.isfinite(edge) or edge <= 0 for edge in (width, height)):
        raise ValueError('Invalid PDF page size')
    scale = min(2.5, MAX_EDGE/max(width, height))
    dpi = max(70, round(72*scale))
    with image(page, pdfium, mixed, scale, rotation) as bitmap:
        detected = detect_correction(api, detector, bitmap, dpi) if detector else None
        if not detected:
            body, confidence = read_image(api, engine, bitmap, dpi)
            if detected == 0 or (body.strip() and confidence >= TEXT_CONFIDENCE):
                return body
    if detected:
        with image(page, pdfium, mixed, scale, (rotation + detected) % 360) as bitmap:
            return read_image(api, engine, bitmap, dpi)[0]
    upright = (-page.get_rotation()) % 360
    if upright == rotation:
        return body
    with image(page, pdfium, mixed, scale, upright) as bitmap:
        alternate, score = read_image(api, engine, bitmap, dpi)
    return alternate if alternate.strip() and (not body.strip() or score > confidence) else body


@contextmanager
def page_recognizer(directory):
    api = tesseract(directory)
    with ExitStack() as engines:
        engine = engines.enter_context(open_engine(api, directory, b'eng+chi_sim'))
        detector = engines.enter_context(open_engine(api, directory, b'osd')) if has_orientation(directory) else None
        yield partial(recognize, api, engine, detector)


def extract(data, max_text):
    directory, _ = verify()
    with page_recognizer(directory) as page_ocr:
        body, limited, _ = extract_pdf(data, max_text, recognize=page_ocr)
        return body, limited
