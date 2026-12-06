"""Fit generated file names to the destination's byte limit."""
import os


def fit_name_suffix(stem, extension, suffix, limit):
    if limit < 0:
        return stem + suffix + extension
    if len(os.fsencode(suffix)) >= limit:
        raise ValueError('A generated file name is too long for this folder.')
    if len(os.fsencode(suffix + extension)) >= limit:
        stem += extension
        extension = ''
    available = limit - len(os.fsencode(suffix + extension))
    # Strip complete characters, including surrogate escapes for original Linux bytes.
    while len(os.fsencode(stem)) > available:
        stem = stem[:-1]
    return stem + suffix + extension


def with_name_suffix(path, suffix, limit):
    name = fit_name_suffix(path.stem, path.suffix, suffix, limit)
    return path.with_name(name)


def copy_path(path, limit, *, occupied=None):
    candidate = with_name_suffix(path, ' copy', limit)
    number = 2
    while candidate == path or (occupied is not None and occupied(candidate)):
        candidate = with_name_suffix(path, f' copy ({number})', limit)
        number += 1
    return candidate
