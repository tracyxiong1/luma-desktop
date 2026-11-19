#!/usr/bin/env python3
"""Run historical v5 and v4 desktop builds against one private profile."""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
documents = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))
helpers, placement = documents['helpers'], documents['placement']
SETTINGS = documents['SETTINGS']
FILES = documents['recovery'].FILES


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def store_status(desk):
    return desk.state()['window_placement_storage']['status']


def wait_rect(desk, app_id, expected):
    def matches():
        live = desk.window(app_id)
        return live and placement.rect(live) == expected

    try:
        wait(matches, f'{app_id} geometry {expected}')
    except AssertionError as error:
        live = desk.window(app_id)
        raise AssertionError(f'{error}, actual: {placement.rect(live) if live else None}') from error


def drag_window(desk, window, frame, dx, dy):
    expected = [window['x']+dx, window['y']+dy, window['width'], window['height']]
    placement.drag(desk, frame, dx, dy, window=window)
    wait_rect(desk, window['app_id'], expected)
    return expected


def drag_settings(desk, window, dx, dy):
    frame = wait(lambda: helpers.read(desk.run/'display-settings.json').get('ui', {})
                 .get('chrome', {}).get('drag'), 'Settings titlebar diagnostics')
    return drag_window(desk, window, frame, dx, dy)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--combined-root', type=Path, required=True, help='built v5 desktop with its matching runtime')
    parser.add_argument('--rollback-root', type=Path, required=True, help='built v4 desktop with its matching runtime')
    args = parser.parse_args()
    combined_root = args.combined_root.resolve(strict=True)
    rollback_root = args.rollback_root.resolve(strict=True)
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='window-placement-migration-', dir=directory))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    sample = home/'Layout.txt'
    sample.write_text('Document Layout Migration\n')
    common = profile/'state/window-placements.json'
    extension = common.with_name('window-document-placements.json')
    checkpoint = common.with_name('document-recovery.json')
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    inputs = ['crates/luma-compositor/src/window_placement.rs',
              'crates/luma-compositor/src/profile_storage.rs',
              'scripts/verify-window-placement-migration.py', 'scripts/verify-session-profile.py',
              'scripts/verify-document-recovery.py']
    result = dict(passed=False, checks=[], builds={}, source_sha256={path: digest(ROOT/path) for path in inputs})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    @contextmanager
    def session(name, root=ROOT, *, restore=True):
        run = base/name
        build = 'debug' if root == ROOT else 'release'
        with helpers.launch(run, home, profile, session_root=root, demo=False, restore_documents=restore,
                            extra_args=('--profile', build), extra_env={'PYTHONDONTWRITEBYTECODE': '1'}) as (_, live):
            executable = digest(Path('/proc')/str(live['compositor_pid'])/'exe')
            assert executable == live['compositor_build']['sha256']
            assert executable == digest(root/'target'/build/'luma-compositor')
            result['builds'][name] = dict(profile=build, core_sha256=executable,
                                          qt_manifest_sha256=live['qt_build']['build_manifest_sha256'])
            with ControlClient(live['runtime']) as control:
                yield helpers.Desktop(run, live, control)

    def wait_restored(desk, settings_rect, reader_rect):
        reader = wait(lambda: desk.window(documents['APP']), 'original reader reopens')
        assert reader['title'] == sample.read_text().strip()
        wait_rect(desk, documents['APP'], reader_rect)
        desk.open_app('System Settings', SETTINGS)
        wait_rect(desk, SETTINGS, settings_rect)

    try:
        with session('combined', combined_root) as desk:
            documents['install_reader'](base, profile)
            files = desk.open_app('Files', FILES)
            reader = documents['open_document'](desk, files, sample)
            entries = wait(lambda: documents['checkpoint'](checkpoint), 'managed document token')
            assert len(entries) == 1
            fingerprint = entries[0].fingerprint
            reader_rect = drag_window(desk, reader, dict(x=85, y=10, width=70, height=16), 43, 19)
            settings = desk.open_app('System Settings', SETTINGS)
            settings_rect = drag_settings(desk, settings, 58, 8)
            wait(lambda: store_status(desk) == 'saved', 'combined placements are durable')
            original = helpers.read(common)
            assert original['version'] == 5 and not extension.exists()
            assert placement.rect(original['windows']['settings']) == settings_rect
            assert placement.rect(documents['record_placement'](common, fingerprint)) == reader_rect
        record('historical v5 writes both layouts through native pointer input')

        legacy_bytes = common.read_bytes()
        with session('unmigrated', rollback_root, restore=False) as desk:
            assert store_status(desk) == 'unavailable'
            settings = desk.open_app('System Settings', SETTINGS)
            assert placement.rect(settings) != settings_rect
        assert common.read_bytes() == legacy_bytes and not extension.exists()
        record('historical v4 cannot restore Settings directly from the unmigrated v5 file')

        obstacle = common.with_name('.window-placements.json.tmp')
        obstacle.mkdir(mode=0o700)
        with session('interrupted') as desk:
            wait(lambda: store_status(desk) == 'write_failed', 'simulated failure replacing the base file')
            assert common.read_bytes() == legacy_bytes
            assert placement.rect(documents['record_placement'](extension, fingerprint)) == reader_rect
        obstacle.rmdir()
        record('interruption after the extension write preserves the complete v5 file')

        with session('upgrade') as desk:
            wait(lambda: store_status(desk) == 'saved', 'migration commit')
            wait_restored(desk, settings_rect, reader_rect)
            migrated = helpers.read(common)
            assert migrated == {**{key: value for key, value in original.items() if key != 'document_windows'},
                                'version': 4}
            assert helpers.read(extension) == {'version': 1, 'document_windows': original['document_windows']}
            assert common.stat().st_mode & 0o777 == extension.stat().st_mode & 0o777 == 0o600
        record('next launch finishes migration and restores both original layouts')

        isolated_bytes = extension.read_bytes()
        with session('rollback', rollback_root, restore=False) as desk:
            desk.open_app('System Settings', SETTINGS)
            wait_rect(desk, SETTINGS, settings_rect)
            changed_rect = drag_settings(desk, desk.window(SETTINGS), -36, -17)
            wait(lambda: store_status(desk) == 'saved', 'real v4 commit')
            assert placement.rect(helpers.read(common)['windows']['settings']) == changed_rect
            assert helpers.read(common)['version'] == 4 and extension.read_bytes() == isolated_bytes
        record('historical v4 restores and moves Settings while preserving the isolated document layout')

        with session('reupgrade') as desk:
            wait_restored(desk, changed_rect, reader_rect)
            assert store_status(desk) == 'ready' and extension.read_bytes() == isolated_bytes
        record('re-upgrade uses the changed v4 rectangle and the original per-document rectangle')

        assert [path_identity(path) for path in reference] == identities
        record('the existing host display and lock remain intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
