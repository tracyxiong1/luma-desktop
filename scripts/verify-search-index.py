#!/usr/bin/env python3
"""Verify the opt-in document index through Settings, the Launcher and a staged writer."""
import argparse
from codecs import BOM_UTF16_BE
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import stat
import subprocess
import sys
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from search_preferences import CACHE, STAGING
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
LOCATIONS = runpy.run_path(str(ROOT/'scripts/verify-search-locations.py'))
SESSION = LOCATIONS['SESSION']
ALL = ['desktop', 'documents', 'downloads']
STABLE = 'Desktop/Briefing.txt'
EDITED = 'Documents/Archive.txt'
PRIVATE = 'Documents/Private.txt'
QUERY = '?? durable check shared'
TEXT = 'A durable check shared by the documents.\n'


def cache_names(path):
    with path.open() as stream:
        json.loads(next(stream))
        return {json.loads(line)[1] for line in stream}


def shell_state(desk):
    return SESSION['read'](desk.run/'shell-state.json')


def close_launcher(desk, *, clear=True):
    if clear:
        desk.send('key', 'ctrl+a', 'BackSpace')
        wait(lambda: shell_state(desk)['catalog_query'] == '', 'next opening starts with an empty query')
    desk.send('key', 'Escape')
    wait(lambda: not shell_state(desk)['catalog_popup_visible'] and not shell_state(desk)['file_search']['worker_pid'],
         'original Launcher and its index closed')


def keep_index(desk, preference, enabled):
    LOCATIONS['location_page'](desk)
    box = wait(lambda: LOCATIONS['read_settings'](desk.run).get('search', {}).get('keep_index'), 'real index checkbox')
    desk.click(wait(lambda: desk.window(LOCATIONS['SETTINGS']), 'actual Settings window'), box)
    wait(lambda: bool(SESSION['read'](preference).get('cache_token')) == enabled
         and LOCATIONS['read_settings'](desk.run)['search']['keeps_index'] == enabled, 'saved index opt-in')


def lookup(desk, locations, names, *, hits, saved):
    LOCATIONS['query'](desk, QUERY)
    state = LOCATIONS['search_view'](desk, locations, names)
    assert state['cache_hits'] == hits and state['cache_saved'] == saved, state
    return state


def first_session(desk, preference, cache, record, product):
    names = [Path(path).name for path in (STABLE, EDITED, PRIVATE)]
    LOCATIONS['location_page'](desk)
    assert not LOCATIONS['read_settings'](desk.run)['search']['keeps_index']
    initial = lookup(desk, ALL, names, hits=0, saved=False)
    LOCATIONS['verify_worker'](initial['worker_pid'], product)
    close_launcher(desk)
    assert not cache.exists()
    record('document search stays memory-only for an existing profile until explicitly enabled')

    keep_index(desk, preference, True)
    session = desk.session
    time.sleep(.15)
    capture(session['display'], session['xauthority'], desk.run/'index-settings.png', session['host_window'])
    lookup(desk, ALL, names, hits=0, saved=True)
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600 and cache_names(cache) == set(names)
    snapshot = cache.stat()
    close_launcher(desk, clear=False)
    LOCATIONS['click_launcher'](desk)
    state = LOCATIONS['search_view'](desk, ALL, names)
    assert state['cache_hits'] == 3 and not state['cache_saved'], state
    assert (cache.stat().st_ino, cache.stat().st_mtime_ns) == (snapshot.st_ino, snapshot.st_mtime_ns)
    close_launcher(desk)
    record('real opt-in writes one private index and a newly opened Launcher reuses it unchanged')


def stale_writer(desk, preference, cache, home, product):
    code = """import sys
from pathlib import Path
from search_index_cache import SearchIndexCache
from search_preferences import read_preferences, preferences_path

cache = SearchIndexCache(read_preferences(preferences_path()), Path(sys.argv[1]), [], [], 512)
write = cache.write
def pause(stream, entries):
    write(stream, entries)
    print('staged', flush=True)
    sys.stdin.readline()
cache.write = pause
cache.save({(Path('Desktop'), 'Fixture.txt'): ((1, 2, 3, 4, 5, 6), 'obsolete fixture')})
assert not cache.saved
"""
    environment = dict(os.environ, PYTHONPATH=str(product/'scripts'),
                       XDG_CONFIG_HOME=str(preference.parent), XDG_STATE_HOME=str(cache.parent))
    with subprocess.Popen([sys.executable, '-c', code, str(home)], env=environment,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as writer:
        try:
            assert select.select([writer.stdout], [], [], 5)[0] and writer.stdout.readline() == b'staged\n'
            staging = cache.with_name(STAGING)
            assert staging.is_file()
            previous = SESSION['read'](preference)['cache_token']
            keep_index(desk, preference, False)
            assert not cache.exists() and not staging.exists()
            keep_index(desk, preference, True)
            assert SESSION['read'](preference)['cache_token'] != previous
            _, error = writer.communicate(input=b'continue\n', timeout=5)
            assert writer.returncode == 0, error.decode()
            assert not cache.exists() and not staging.exists()
        finally:
            if writer.poll() is None:
                writer.kill()


def reopened_session(desk, preference, cache, home, record, product):
    name = Path(STABLE).name
    lookup(desk, ALL, [name], hits=1, saved=True)
    assert cache_names(cache) == {name, Path(EDITED).name}
    close_launcher(desk)
    record('session restart reuses unchanged text and retires an edited body and a now-unreadable file')

    header, *entries = cache.read_text().splitlines()
    previous = dict(json.loads(header), version=8)
    # A previous worker couldn't extract the UTF-16 document.
    older = [entry for entry in entries if json.loads(entry)[1] != name]
    cache.write_text('\n'.join([json.dumps(previous), *older])+'\n')
    migrated = lookup(desk, ALL, [name], hits=0, saved=True)
    LOCATIONS['verify_worker'](migrated['worker_pid'], product)
    assert json.loads(cache.read_text().splitlines()[0])['version'] == 9
    assert cache_names(cache) == {name, Path(EDITED).name}
    close_launcher(desk)
    record('a previous text index is rebuilt so UTF-16 appears without changing the saved opt-in')

    with cache.open() as source:
        header = source.readline()
    cache.write_text(header+'null\n')
    lookup(desk, ALL, [name], hits=0, saved=True)
    assert cache_names(cache) == {name, Path(EDITED).name}
    close_launcher(desk)
    record('a corrupt cache is rebuilt from readable files through the normal query path')

    cache.unlink()
    cache.mkdir()
    lookup(desk, ALL, [name], hits=0, saved=False)
    close_launcher(desk)
    assert not cache.with_name(STAGING).exists()
    cache.rmdir()
    lookup(desk, ALL, [name], hits=0, saved=True)
    close_launcher(desk)
    record('an unwritable cache destination keeps memory search usable and recovers on the next opening')

    LOCATIONS['location_page'](desk)
    old = SESSION['read'](preference)['cache_token']
    remaining = ['desktop', 'downloads']
    LOCATIONS['change'](desk, preference, 'documents', remaining)
    assert not cache.exists() and SESSION['read'](preference)['cache_token'] != old
    lookup(desk, remaining, [name], hits=0, saved=True)
    assert cache_names(cache) == {name}
    close_launcher(desk)
    record('changing scope discards the old snapshot and the next index has only allowed files')

    stale_writer(desk, preference, cache, home, product)
    record('turning persistence off removes the committed and staged indexes and a prior writer cannot restore them')
    keep_index(desk, preference, False)
    lookup(desk, remaining, [name], hits=0, saved=False)
    close_launcher(desk)
    assert not cache.exists()
    record('opting out preserves body search and stops creating on-disk snapshots')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'search-index-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    for location in ('Desktop', 'Documents', 'Downloads'):
        (home/location).mkdir(parents=True, mode=0o700)
    (home/STABLE).write_bytes(BOM_UTF16_BE + TEXT.encode('utf-16-be'))
    for name in (EDITED, PRIVATE):
        (home/name).write_text(TEXT)
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    preference = profile/'config/file-search.json'
    cache = profile/'state'/CACHE
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-search-index.py', 'scripts/verify-search-locations.py', 'scripts/search_preferences.py',
               'scripts/search_index_cache.py', 'scripts/search_locations.py', 'scripts/file_search_worker.py',
               'shell/file_search.py', 'shell/main.py', 'settings/Displays.qml', 'settings/Search.qml')
    result = dict(passed=False, remote=args.remote_input, checks=[], compositor_builds=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
            paths = ('scripts/file_search_worker.py', 'scripts/search_index_cache.py',
                     'scripts/search_preferences.py', 'shell/file_search.py', 'settings/Search.qml')
            result['installed_sources'] = {path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in paths}
            assert all(result['installed_sources'][path] == result['source_sha256'][path] for path in paths)
        for stage in ('initial', 'reopened'):
            if stage == 'reopened':
                edited = home/EDITED
                metadata = edited.stat()
                edited.write_text(TEXT.replace('shared', 'edited'))
                os.utime(edited, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
                (home/PRIVATE).chmod(0)
            run = base/stage
            with launch(run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
                result['compositor_builds'].append(session['compositor_build']['sha256'])
                if bundle:
                    proof['verify_compositor'](session, product, bundle)
                    proof['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        if stage == 'initial':
                            first_session(desk, preference, cache, record, product)
                        else:
                            reopened_session(desk, preference, cache, home, record, product)
                    finally:
                        if remote:
                            remote.close(control)
            assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('each isolated session cleans up and leaves the reference display untouched')
        if bundle:
            assert Releases(Path(args.installed_bundle[0])).validate(bundle['name']) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (home/PRIVATE).chmod(0o600)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
