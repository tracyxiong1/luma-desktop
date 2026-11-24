"""Format local locations as text for a clipboard offer."""
import os
from pathlib import Path


def location_text(paths, urls):
    if urls:
        return '\n'.join(Path(path).as_uri() for path in paths)

    error = 'Copy the URL for paths with line breaks or non-UTF-8 bytes.'
    try:
        lines = [os.fsencode(path).decode('utf-8') for path in paths]
    except UnicodeDecodeError as cause:
        raise ValueError(error) from cause
    if any('\n' in line or '\r' in line for line in lines):
        raise ValueError(error)
    return '\n'.join(lines)
