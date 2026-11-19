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


def main():
    parent, mode = sys.argv[1:]
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return LIMITED
    resource.setrlimit(resource.RLIMIT_CPU, (1, 1))
    resource.setrlimit(resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_DOCUMENT_TEXT, MAX_DOCUMENT_TEXT))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        data = sys.stdin.buffer.read(MAX_DOCUMENT_BYTES+1)
        if len(data) > MAX_DOCUMENT_BYTES:
            return LIMITED
        if mode == 'pdf':
            from pdf_search_extract import extract
            body, limited = extract(data, MAX_DOCUMENT_TEXT)
        elif mode in FORMATS:
            from office_search_extract import extract
            body, limited = extract(data, mode, MAX_DOCUMENT_TEXT)
        else:
            return UNSUPPORTED
        if limited or len(body) > MAX_DOCUMENT_TEXT:
            return LIMITED
        if not body:
            return UNSUPPORTED
        sys.stdout.buffer.write(body)
        return 0
    except (ImportError, OSError, RuntimeError, ValueError):
        return LIMITED


if __name__ == '__main__':
    raise SystemExit(main())
