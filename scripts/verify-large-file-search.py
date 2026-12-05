#!/usr/bin/env python3
"""Exercise the filename index above its former directory and row limits."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import time
from unittest.mock import patch

from control_client import ControlClient
from file_search_worker import Index, LIMIT_RESULTS, LIMIT_ROWS
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
LOCATIONS = runpy.run_path(str(ROOT/'scripts/verify-search-locations.py'))
SESSION = LOCATIONS['SESSION']
ALL = ['desktop', 'documents', 'downloads']
FILE_COUNT = 32000


def finish(index):
    for _ in range(100):
        if not index.busy:
            break
        index.advance()
    assert not index.busy


def verify_scan_batches(base, record):
    first, last = base/'A', base/'Z'
    first.mkdir()
    last.mkdir()
    for number in range(3):
        (first/f'First {number}.txt').touch()
    late = last/'Late arrival.txt'
    late.touch()

    with patch.multiple('file_search_worker', SCAN_BATCH=2, LIMIT_ROWS=3):
        index = Index(base, (first, last))
        try:
            index.advance()
            assert index.scan is not None and index.busy and not index.directories
            finish(index)
            assert index.rows == 3 and index.limited and not index.find('late')[0]
            index.retry()
            assert not index.busy

            (first/'First 0.txt').unlink()
            index.events()
            finish(index)
            rows, truncated = index.find('late')
            assert [row['name'] for row in rows] == [late.name] and not truncated and not index.limited
            record('a scan yields at a batch boundary and a capped directory fills available capacity after deletion')

            index.queue(Path('A'))
            for number in range(4):
                (first/f'Retired {number}.txt').touch()
            index.advance()
            assert index.scan is not None
            first.rename(base/'Displaced')
            first.mkdir()
            (first/'Replacement.txt').touch()
            finish(index)
            assert not index.find('retired')[0] and len(index.find('replacement')[0]) == 1
            record('a directory replaced during an active scan cannot publish its old snapshot')

            newcomer = first/'Missed watch event.txt'
            newcomer.touch()
            # Distinguish the metadata even on a filesystem with coarse timestamps.
            fresh = first.stat()
            os.utime(first, ns=(fresh.st_atime_ns, fresh.st_mtime_ns + 1_000_000_000))
            index.retry()
            finish(index)
            assert len(index.find('missed watch event')[0]) == 1
            record('the fallback detects changed root metadata without rereading unchanged watched roots')
        finally:
            if index.scan is not None:
                index.scan.close()
            os.close(index.fd)


def verify_name_budget(base, record):
    expanded = base/('Register ' + '\ufdfa' * 32 + '.txt')
    expanded.touch()
    with patch('file_search_worker.LIMIT_NAME_BYTES', 512):
        index = Index(base.parent, (base,))
        try:
            finish(index)
            assert index.limited and index.rows == index.name_bytes == 0
            new = base/'Register recovered.txt'
            expanded.rename(new)
            index.events()
            finish(index)
            rows, truncated = index.find('register')
            assert [row['name'] for row in rows] == [new.name] and not truncated and not index.limited
            record('expanded Unicode names respect the memory budget and a shorter name is indexed after rename')
        finally:
            os.close(index.fd)


def prepare_names(home, count):
    documents = home/'Documents'
    for site in ('Desktop', 'Documents', 'Downloads'):
        (home/site).mkdir(parents=True)
    fd = os.open(documents, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for number in range(count):
            file_fd = os.open(f'Archive ledger {number:05d}.txt', os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                              0o600, dir_fd=fd)
            os.close(file_fd)
    finally:
        os.close(fd)
    return documents


def prepare(home):
    documents = prepare_names(home, FILE_COUNT)
    with os.scandir(documents) as entries:
        for ordinal, entry in enumerate(entries, start=1):
            if ordinal == FILE_COUNT - 500:
                return Path(entry.path), ordinal
    raise AssertionError('Large directory fixture is incomplete')


def process_status(pid):
    fields = {}
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        key, _, value = line.partition(':')
        if key in ('VmRSS', 'VmHWM'):
            fields[key.replace('Vm', '').lower()+'_kib'] = int(value.split()[0])
    assert fields.keys() == {'rss_kib', 'hwm_kib'}
    return fields


def exercise(desk, home, source, ordinal, record, product):
    def snapshot():
        return SESSION['read'](desk.run/'shell-state.json')

    def broad():
        shell = snapshot()
        state, rows = shell.get('file_search', {}), shell.get('filtered_catalog', [])
        if not state.get('busy', True) and len(rows) == LIMIT_RESULTS and all(row.get('file_result') for row in rows):
            return state, rows

    started = time.monotonic()
    LOCATIONS['query'](desk, '? archive ledger')
    state, rows = wait(broad, 'ranked result window in the real Launcher')
    pid = state['worker_pid']
    LOCATIONS['verify_worker'](pid, product)
    assert state['limited'] and 'Search limits reached' in state['message']
    assert [row['name'] for row in rows] == [f'Archive ledger {i:05d}.txt' for i in range(LIMIT_RESULTS)]
    record('a broad search shows the ranked result window with a truthful truncation indication',
           fixture_files=FILE_COUNT, results=len(rows), wall_ms=round((time.monotonic()-started)*1000),
           **process_status(pid))

    terms = f'? archive ledger {source.stem.split()[-1]}'
    started = time.monotonic()
    desk.send('type', '--clearmodifiers', '--', ' '+source.stem.split()[-1])
    wait(lambda: snapshot()['catalog_query'] == terms, 'refined query delivered')
    state = LOCATIONS['search_view'](desk, ALL, [source.name])
    assert state['worker_pid'] == pid and not state['limited']
    record('refining the existing query finds a file read beyond the former per-directory and total budgets',
           enumeration_position=ordinal, wall_ms=round((time.monotonic()-started)*1000),
           **process_status(pid))

    started = time.monotonic()
    destination = home/'Downloads'/source.name
    source.rename(destination)
    wait(lambda: not snapshot()['file_search']['busy'] and any(
        row.get('name') == source.name and row.get('detail') == 'Downloads'
        for row in snapshot()['filtered_catalog']), 'moved result follows its current path')
    record('the open result tracks an actual move out of the large directory',
           wall_ms=round((time.monotonic()-started)*1000), **process_status(pid))

    desk.send('keydown', 'Return')
    destination.unlink()
    LOCATIONS['search_view'](desk, ALL, [])
    desk.send('keyup', 'Return')
    assert snapshot()['catalog_popup_visible'] and not snapshot()['content_open']['request']
    desk.send('key', 'Escape')
    wait(lambda: not Path(f'/proc/{pid}').exists(), 'large-tree worker reaped')
    record('deleting a result revokes a held selection and Escape reaps the large-tree worker')


def exercise_capacity(desk, home, record, product):
    measure = LOCATIONS['worker_measurement']
    view = LOCATIONS['search_view']
    marker = 'Late capacity witness.txt'
    (home/'Downloads'/marker).touch(mode=0o600)
    started = time.monotonic()
    LOCATIONS['query'](desk, '? late capacity witness')
    state = view(desk, ALL, [], message='Search limits reached')
    original = measure(state['worker_pid'], product)
    assert state['limited']
    record('the shipped row cap omits a match in a later enabled location and explains the incomplete search',
           files=LIMIT_ROWS + 1, row_limit=LIMIT_ROWS, worker=original,
           wall_ms=round((time.monotonic()-started)*1000))

    started = time.monotonic()
    (home/'Documents'/'Archive ledger 00000.txt').unlink()
    state = view(desk, ALL, [marker])
    sample = measure(state['worker_pid'], product)
    assert not state['limited']
    assert (sample['pid'], sample['start_ticks']) == (original['pid'], original['start_ticks'])
    record('removing an indexed file admits the omitted match in the same Launcher worker',
           files=LIMIT_ROWS, worker=sample, wall_ms=round((time.monotonic()-started)*1000))

    desk.send('key', 'Escape')
    wait(lambda: not Path(f"/proc/{original['pid']}").exists(), 'capped filename worker retired')
    record('closing the Launcher reaps the capped filename worker')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--capacity', action='store_true', help='exercise the shipped row cap and in-place recovery')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='large-file-search-', dir=ROOT/'.local/verification'))
    run = base/'session'
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-large-file-search.py', 'scripts/file_search_worker.py',
               'scripts/application_catalog_watch.py', 'scripts/verify-search-locations.py',
               'scripts/verify-session-profile.py', 'shell/main.py', 'shell/file_search.py', 'shell/Shell.qml')
    result = dict(passed=False, remote=args.remote_input, capacity=args.capacity, checks=[], source_sha256={
        name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})

    def record(name, **data):
        result['checks'].append(dict(name=name, passed=True, **data))
        print(name, data, flush=True)

    try:
        product, manifest, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = manifest
            path = 'scripts/file_search_worker.py'
            assert hashlib.sha256((product/path).read_bytes()).hexdigest() == result['source_sha256'][path]
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        if not args.capacity:
            with tempfile.TemporaryDirectory(prefix='scan-fixture-', dir=base) as directory:
                verify_scan_batches(Path(directory), record)
            with tempfile.TemporaryDirectory(prefix='name-fixture-', dir=base) as directory:
                verify_name_budget(Path(directory), record)
        with tempfile.TemporaryDirectory(prefix='bulk-fixture-', dir=base) as directory:
            fixture = Path(directory)
            home, profile = fixture/'home', fixture/'profile'
            if args.capacity:
                prepare_names(home, LIMIT_ROWS)
            else:
                source, ordinal = prepare(home)
            lease = SessionProfile(profile)
            try:
                (profile/'config/user-dirs.dirs').write_text(
                    'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
            finally:
                lease.close()
            with launch(run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
                result['compositor_sha256'] = session['compositor_build']['sha256']
                if manifest:
                    proof['verify_compositor'](session, product, manifest)
                    proof['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        if args.capacity:
                            exercise_capacity(desk, home, record, product)
                        else:
                            exercise(desk, home, source, ordinal, record, product)
                    finally:
                        if remote:
                            remote.close(control)
            assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        if manifest:
            result['sealed_after_run'] = Releases(Path(args.installed_bundle[0])).validate(manifest['name']) == (product, manifest)
            assert result['sealed_after_run']
        record('the isolated session and fixture were removed with the existing display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
