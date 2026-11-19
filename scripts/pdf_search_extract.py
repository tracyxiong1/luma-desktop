"""Extract selectable PDF text without giving the parser a source filename."""
from contextlib import closing
import sys

from preview_runtime import verify


MAX_PDF_PAGES = 24


def extract(data, max_text):
    if not data.lstrip().startswith(b'%PDF-'):
        return b'', False
    sys.path.insert(0, str(verify()))
    import pypdfium2 as pdfium

    if pdfium.PDFIUM_INFO.flags:
        return b'', True
    try:
        with pdfium.PdfDocument(data) as document:
            if pdfium.raw.FPDF_GetSecurityHandlerRevision(document) != -1:
                return b'', False
            pages = len(document)
            if pages > MAX_PDF_PAGES:
                return b'', True
            body = bytearray()
            for index in range(pages):
                with closing(document[index]) as page, closing(page.get_textpage()) as text:
                    if text.count_chars() > max_text:
                        return b'', True
                    block = text.get_text_bounded().encode('utf-8', 'replace')
                    if len(body) + len(block) + 1 > max_text:
                        return b'', True
                    body.extend(block)
                    body.extend(b'\n')
    except pdfium.PdfiumError:
        return b'', False
    return body, False
