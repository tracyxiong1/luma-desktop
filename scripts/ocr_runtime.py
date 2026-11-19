"""Locate and verify the optional private OCR runtime."""
import hashlib
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT/'dependencies/ocr/runtime.sha256'
DIRECTORY = ROOT/'.local/document-ocr'
LIBRARIES = Path('usr/lib/x86_64-linux-gnu')
MODELS = Path('usr/share/tesseract-ocr/5/tessdata')


def verify(directory=DIRECTORY):
    directory = directory.resolve(strict=True)
    lock = LOCK.read_bytes()
    for line in lock.decode('ascii').splitlines():
        digest, member = line.split()
        path = (directory/member).resolve(strict=True)
        if not path.is_relative_to(directory) or not path.is_file():
            raise ValueError(f'Invalid OCR dependency: {member}')
        with path.open('rb') as source:
            actual = hashlib.file_digest(source, 'sha256').hexdigest()
        if actual != digest:
            raise ValueError(f'OCR dependency does not match the runtime lock: {member}')
    return directory, hashlib.sha256(lock).hexdigest()


if __name__ == '__main__':
    print(*verify(Path(sys.argv[1]) if len(sys.argv) > 1 else DIRECTORY))
