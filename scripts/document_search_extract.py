"""Run one bounded structured-document text extraction."""
import ctypes
import os
import resource
import sys


FORMATS = ('pdf', 'docx', 'xlsx', 'pptx', 'odt', 'ods', 'odp')
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_DOCUMENT_TEXT = 64 * 1024
UNSUPPORTED = 2
LIMITED = 3
NEEDS_OCR = 4
PARTIAL = 5
DOCUMENT_MEMORY = 192 * 1024 * 1024
OCR_MEMORY = 384 * 1024 * 1024


def main():
    parent, mode = sys.argv[1:]
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return LIMITED
    ocr = mode == 'pdf-ocr'
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3) if ocr else (1, 1))
    resource.setrlimit(resource.RLIMIT_AS, (OCR_MEMORY if ocr else DOCUMENT_MEMORY,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_DOCUMENT_TEXT, MAX_DOCUMENT_TEXT))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        data = sys.stdin.buffer.read(MAX_DOCUMENT_BYTES+1)
        if len(data) > MAX_DOCUMENT_BYTES:
            return LIMITED
        scanned = False
        if mode == 'pdf-ocr':
            from pdf_search_ocr import extract
            body, limited = extract(data, MAX_DOCUMENT_TEXT)
        elif mode in ('pdf', 'pdf-detect-scan'):
            from pdf_search_extract import extract
            body, limited, scanned = extract(data, MAX_DOCUMENT_TEXT, detect_scans=mode == 'pdf-detect-scan')
        elif mode in FORMATS:
            from office_search_extract import extract
            body, limited = extract(data, mode, MAX_DOCUMENT_TEXT)
        else:
            return UNSUPPORTED
        if len(body) > MAX_DOCUMENT_TEXT or (limited and not body):
            return LIMITED
        if not body:
            return UNSUPPORTED
        sys.stdout.buffer.write(body)
        if limited:
            return PARTIAL
        if scanned:
            return NEEDS_OCR
        return 0
    except (ImportError, OSError, RuntimeError, ValueError):
        return LIMITED


if __name__ == '__main__':
    raise SystemExit(main())
