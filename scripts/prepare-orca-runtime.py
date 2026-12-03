#!/usr/bin/env python3
"""Prepare an opt-in Orca compatibility runtime from a private Debian runtime."""
import argparse
import json
from pathlib import Path

from orca_compat import EVENT_MANAGER, INPUT_EVENT, ORCA, ORCA_ENTRY, find_recipe, prepare


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True, type=Path, help='private, extracted Debian Orca runtime')
    parser.add_argument('--output', required=True, type=Path, help='destination for the compatibility runtime')
    args = parser.parse_args()
    try:
        base = args.base.expanduser().resolve(strict=True)
        requested = args.output.expanduser().absolute()
        output = requested.parent.resolve() / requested.name
        if output.is_relative_to(base):
            raise ValueError('Choose an output outside the base runtime')
        recipe = find_recipe(base)
        if recipe is None:
            raise ValueError(f'Unsupported Debian Orca entry point: {base / ORCA_ENTRY}')
        reused = prepare(base, output, recipe)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    result = dict(base=str(base), runtime=str(output), version=recipe.version,
                  patched_modules={str(path.relative_to(ORCA)): sha for path, sha in recipe.patched.items()
                                   if path.is_relative_to(ORCA)},
                  entry_sha256=recipe.patched[ORCA_ENTRY],
                  reused=reused)
    if EVENT_MANAGER in recipe.patched:
        result.update(event_manager_sha256=recipe.patched[EVENT_MANAGER],
                      input_event_sha256=recipe.patched[INPUT_EVENT])
    print(json.dumps(result))


if __name__ == '__main__':
    main()
