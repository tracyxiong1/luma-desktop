"""Extract selectable PDF text without giving the parser a source filename."""
from contextlib import closing
import ctypes
import os
import resource
import sys

from preview_runtime import verify


MAX_PDF_BYTES = 2 * 1024 * 1024
MAX_PDF_PAGES = 24
MAX_PDF_TEXT = 64 * 1024
UNSUPPORTED = 2
LIMITED = 3


def extract(data):
    if not data.lstrip().startswith(b'%PDF-'):
        return UNSUPPORTED, b''
    sys.path.insert(0, str(verify()))
    import pypdfium2 as pdfium

    if pdfium.PDFIUM_INFO.flags:
        return LIMITED, b''
    try:
        with pdfium.PdfDocument(data) as document:
            if pdfium.raw.FPDF_GetSecurityHandlerRevision(document) != -1:
                return UNSUPPORTED, b''
            pages = len(document)
            if pages > MAX_PDF_PAGES:
                return LIMITED, b''
            body = bytearray()
            for index in range(pages):
                with closing(document[index]) as page, closing(page.get_textpage()) as text:
                    if text.count_chars() > MAX_PDF_TEXT:
                        return LIMITED, b''
                    block = text.get_text_bounded().encode('utf-8', 'replace')
                    if len(body) + len(block) + 1 > MAX_PDF_TEXT:
                        return LIMITED, b''
                    body.extend(block)
                    body.extend(b'\n')
    except pdfium.PdfiumError:
        return UNSUPPORTED, b''
    return 0, body


def main():
    parent = int(sys.argv[1])
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        return LIMITED
    resource.setrlimit(resource.RLIMIT_CPU, (1, 1))
    resource.setrlimit(resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PDF_TEXT, MAX_PDF_TEXT))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        data = sys.stdin.buffer.read(MAX_PDF_BYTES+1)
        if len(data) > MAX_PDF_BYTES:
            return LIMITED
        status, body = extract(data)
        if not status:
            sys.stdout.buffer.write(body)
        return status
    except (ImportError, OSError, RuntimeError, ValueError):
        return LIMITED


if __name__ == '__main__':
    raise SystemExit(main())
