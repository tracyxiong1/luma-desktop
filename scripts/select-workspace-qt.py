#!/usr/bin/env python3
"""Select a validated Qt build for new workspace sessions without switching a live prefix."""
import argparse
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import qt_runtime


def select(active, candidate):
    builds = active.parent/'qt-wayland-builds'
    record = builds/'workspace-selection'
    if candidate is None:
        record.unlink(missing_ok=True)
        return
    previous = active.resolve(strict=True)
    prefix = candidate.expanduser().resolve(strict=True)
    build = prefix.parent.name
    if (prefix != builds/build/'runtime' or not re.fullmatch('build-[a-zA-Z0-9-]+', build)
            or '\n' in str(previous) or prefix == previous):
        raise ValueError('Choose a different runtime under .local/qt-wayland-builds/build-*/runtime')
    qt_runtime.validate_build(prefix, qt_runtime.runtime_libraries())
    with NamedTemporaryFile('w', dir=builds, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(f'{previous}\n{build}\n')
    try:
        temporary.replace(record)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--select', type=Path, metavar='PREFIX', help='runtime from --no-activate')
    action.add_argument('--clear', action='store_true', help='return new shells to the active prefix')
    args = parser.parse_args()
    try:
        select(qt_runtime.PREFIX, args.select)
    except (OSError, KeyError, RuntimeError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
