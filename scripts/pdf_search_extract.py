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


def extract(data, max_text, *, detect_scans):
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
            for index in range(pages):
                with closing(document[index]) as page, closing(page.get_textpage()) as text:
                    if text.count_chars() > max_text:
                        return b'', True, False
                    block = text.get_text_bounded().encode('utf-8', 'replace')
                    if len(body) + len(block) + 1 > max_text:
                        return b'', True, False
                    body.extend(block)
                    body.extend(b'\n')
            if detect_scans and not body.decode('utf-8').strip():
                for index in range(pages):
                    with closing(document[index]) as page:
                        if has_image(pdfium, page):
                            if pages > MAX_SCAN_PAGES:
                                return b'', True, False
                            return b'', False, True
    except pdfium.PdfiumError:
        return b'', False, False
    return body, False, False


def has_image(pdfium, page):
    images = page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,))
    return next(images, None) is not None
