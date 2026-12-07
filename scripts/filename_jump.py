"""Find a filename prefix in the current display order."""
from itertools import chain
from unicodedata import normalize


def fold_name(name):
    return normalize('NFC', name.casefold())


def find_name_prefix(rows, prefix, current, include_current):
    if not 0 < len(prefix) <= 64 or not prefix.isprintable():
        return -1
    needle = fold_name(prefix)
    start = max(0, current + (0 if include_current else 1))
    for index in chain(range(start, len(rows)), range(min(start, len(rows)))):
        if fold_name(rows[index]['name']).startswith(needle):
            return index
    return -1
