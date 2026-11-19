"""Extract selectable PDF text without giving the parser a source filename."""
from contextlib import closing
import sys

from preview_runtime import verify


MAX_PDF_PAGES = 24
MAX_SCAN_PAGES = 3


def load_pdfium():
    sys.path.insert(0, str(verify()))
    import pypdfium2 as pdfium
    if pdfium.PDFIUM_INFO.flags:
        raise RuntimeError('PDF search requires the locked PDFium build')
    return pdfium


def extract(data, max_text, *, detect_scans=False, recognize=None):
    if not data.lstrip().startswith(b'%PDF-'):
        return b'', False, False
    pdfium = load_pdfium()
    try:
        with pdfium.PdfDocument(data) as document:
            if pdfium.raw.FPDF_GetSecurityHandlerRevision(document) != -1:
                return b'', False, False
            pages = len(document)
            if pages > MAX_PDF_PAGES:
                return b'', True, False
            body = bytearray()
            scanned = 0
            inspect_images = detect_scans or recognize is not None
            for index in range(pages):
                with closing(document[index]) as page:
                    with closing(page.get_textpage()) as text:
                        if text.count_chars() > max_text:
                            return b'', True, False
                        selectable = text.get_text_bounded()
                    block = selectable.encode('utf-8', 'replace')
                    if (inspect_images and scanned <= MAX_SCAN_PAGES
                            and not selectable.strip() and has_image(pdfium, page)):
                        scanned += 1
                        if recognize is not None:
                            if scanned > MAX_SCAN_PAGES:
                                return b'', True, False
                            block = recognize(pdfium, page)
                    if len(body) + len(block) + 1 > max_text:
                        return b'', True, False
                    body.extend(block)
                    body.extend(b'\n')
    except pdfium.PdfiumError:
        return b'', False, False
    return body, scanned > MAX_SCAN_PAGES, detect_scans and 0 < scanned <= MAX_SCAN_PAGES


def has_image(pdfium, page):
    images = page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,))
    return next(images, None) is not None
