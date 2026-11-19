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
            blocks, scans, mixed = [], [], []
            size = 0
            inspect_images = detect_scans or recognize is not None
            for index in range(pages):
                with closing(document[index]) as page:
                    with closing(page.get_textpage()) as text:
                        if text.count_chars() > max_text:
                            return b'', True, False
                        selectable = text.get_text_bounded()
                    block = selectable.encode('utf-8', 'replace')
                    size += len(block) + 1
                    if size > max_text:
                        return b'', True, False
                    blocks.append(block + b'\n')
                    if inspect_images and has_image(pdfium, page):
                        (mixed if selectable.strip() else scans).append(index)
            if len(scans) > MAX_SCAN_PAGES:
                return b''.join(blocks), True, False
            # Spend the page allowance on textless scans before augmenting pages with usable text.
            candidates = scans + mixed
            if recognize is None:
                return b''.join(blocks), False, detect_scans and bool(candidates)
            for index in sorted(candidates[:MAX_SCAN_PAGES]):
                with closing(document[index]) as page:
                    block = recognize(pdfium, page, index in mixed).strip()
                    if not block:
                        continue
                    size += len(block) + 1
                    if size > max_text:
                        return b'', True, False
                    blocks[index] += block + b'\n'
            return b''.join(blocks), len(candidates) > MAX_SCAN_PAGES, False
    except pdfium.PdfiumError:
        return b'', False, False


def has_image(pdfium, page):
    images = page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,))
    return next(images, None) is not None
