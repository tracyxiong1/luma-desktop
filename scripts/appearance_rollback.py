#!/usr/bin/env python3
"""Prepare a separate configuration for bc8400f and merge its appearance edits offline.

Keep using the original home for documents. Data, state and other configuration
in the rollback profile stay there for separate review after the merge.
The rollback copy omits the temporary browser pin that bc8400f could reopen
with a different executable. The original retains its pin and position.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile

from appearance_preferences import Preferences, TOKENS_PATH, parse_preference
from desktop_catalog import SESSION_BROWSER_ID
from profile_record import read_private_json, write_private_json
from profilectl import checkpoint_locked, publish
from session_profile import DIRECTORY_FLAGS, SessionProfile


APPEARANCE = Path('config/luma/appearance.json')
DOCK_PINS = Path('config/luma/dock-pins.json')
BASELINE = '.luma-appearance-rollback.json'
SCHEMA = 'luma.appearance-rollback.bc8400f.v1'
LIMIT = 64 * 1024
# Only these keys are writable by bc8400f. A missing optional key can be a
# deliberate reset, whereas omission of any newer key must never erase it.
LEGACY_KEYS = (
    'scheme', 'reduce_motion', 'high_contrast', 'accent', 'translucent_menu_bar',
    'translucent_dock', 'translucent_popups', 'application_blur', 'dock_auto_hide',
    'dock_size', 'dock_position', 'dock_magnification', 'menu_bar_auto_hide',
    'hot_corners', 'wallpaper_click', 'title_bar_double_click', 'tile_margins',
    'tile_by_dragging', 'fill_by_dragging', 'tile_with_alt', 'dock_separate_minimized',
    'desktop_item_order', 'dock_recent_apps',
)


def identity(profile):
    info = os.fstat(profile.fd)
    return [info.st_dev, info.st_ino]


def read_document(profile):
    path = profile.path / APPEARANCE
    if path.parent.is_symlink():
        raise ValueError('Refusing a redirected appearance directory')
    try:
        doc = read_private_json(path, LIMIT)
    except FileNotFoundError:
        return None
    if doc is None:
        raise ValueError('Invalid appearance document')
    return doc


def canonical(document):
    if document is None:
        return Preferences().document()
    if not isinstance(document, dict) or type(document.get('version')) is not int:
        raise ValueError('Invalid appearance document')
    return parse_preference(document, json.loads(TOKENS_PATH.read_bytes())).document()


def filter_rollback_pins(profile):
    # Only change the staged copy. Merge never imports Dock edits, so dropping
    # the ambiguous alias here cannot be interpreted as an explicit unpin.
    path = profile.path / DOCK_PINS
    try:
        doc = read_private_json(path, 2 * 1024 * 1024)
    except FileNotFoundError:
        return
    if (not isinstance(doc, dict) or type(doc.get('version')) is not int or doc['version'] != 1
            or not isinstance(doc.get('entries'), list) or not all(isinstance(pin, str) for pin in doc['entries'])):
        raise ValueError('Invalid Dock preferences for rollback')
    if SESSION_BROWSER_ID in doc['entries']:
        doc['entries'] = [pin for pin in doc['entries'] if pin != SESSION_BROWSER_ID]
        write_private_json(path, doc)


def prepare(source, rollback):
    rollback = rollback.expanduser().absolute()
    with closing(SessionProfile(source, existing=True)) as current:
        if rollback.parent.resolve().is_relative_to(current.path):
            raise ValueError('Place the rollback profile outside the source profile')
        # Keep the source lease until the matching checkpoint and baseline
        # have both been synced and published.
        parent = os.open(rollback.parent, DIRECTORY_FLAGS)
        try:
            with tempfile.TemporaryDirectory(prefix='.rollback-', dir=f'/proc/self/fd/{parent}') as stage:
                branch = checkpoint_locked(current, Path(stage) / 'profile')
                with closing(SessionProfile(branch, existing=True)) as copy:
                    document = read_document(copy)
                    baseline = canonical(document) if document is not None else None
                    filter_rollback_pins(copy)
                    write_private_json(branch / BASELINE, dict(schema=SCHEMA, source=identity(current),
                                                              appearance=baseline))
                    publish(parent, Path(stage).name + '/profile', rollback.name)
        finally:
            os.close(parent)


def merged_document(base, current, legacy):
    if base is not None and (current is None or legacy is None):
        raise ValueError('Appearance file removed after checkpoint, keeping both profiles')
    before, now, other = map(canonical, (base, current, legacy))
    updated = dict(current if current is not None else now)
    changed = []
    # A schedule is one setting. Combining its two ends independently could
    # produce a pair the user never chose or two identical times.
    groups = [(key,) for key in LEGACY_KEYS] + [('light_at', 'dark_at')]
    for keys in groups:
        previous, ours, theirs = [[doc.get(k) for k in keys] for doc in (before, now, other)]
        if theirs == previous or theirs == ours:
            continue
        if ours != previous:
            raise ValueError(f'Conflicting appearance edit ({keys[0]}), keeping both profiles')
        for key in keys:
            if key in other:
                updated[key] = other[key]
            else:
                updated.pop(key, None)
        changed.extend(keys)
    return updated, changed, other


def merge(source, rollback):
    with closing(SessionProfile(source, existing=True)) as current, \
            closing(SessionProfile(rollback, existing=True)) as branch:
        baseline = read_private_json(branch.path / BASELINE, LIMIT * 2)
        if (not isinstance(baseline, dict) or baseline.get('schema') != SCHEMA
                or baseline.get('source') != identity(current) or 'appearance' not in baseline):
            raise ValueError('Rollback baseline does not match this profile')
        legacy = read_document(branch)
        updated, changed, imported = merged_document(baseline['appearance'], read_document(current), legacy)
        if changed:
            path = current.path / APPEARANCE
            path.parent.mkdir(mode=0o700, exist_ok=True)
            write_private_json(path, updated)
        # A retry after a successful import must not replay the same edit
        # over a later choice in the new session. Advance only after saving.
        if legacy is not None and baseline['appearance'] != imported:
            baseline['appearance'] = imported
            try:
                write_private_json(branch.path / BASELINE, baseline)
            except OSError as error:
                raise RuntimeError('Merged appearance, but failed to advance the baseline. Retry offline.') from error
        return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'merge'))
    parser.add_argument('source', type=Path, help='original, inactive profile')
    parser.add_argument('rollback', type=Path, help='separate profile for bc8400f')
    args = parser.parse_args()
    try:
        if args.action == 'prepare':
            prepare(args.source, args.rollback)
            print('Use the rollback profile with bc8400f. Keep the original for the next upgrade.')
        else:
            print(json.dumps(dict(merged=merge(args.source, args.rollback))))
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f'Appearance rollback failed: {error}\n')


if __name__ == '__main__':
    main()
