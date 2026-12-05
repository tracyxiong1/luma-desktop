#!/usr/bin/env python3
"""Verify progressive real Launcher body search with a large private corpus."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from control_client import ControlClient
from file_search_worker import Index, MAX_BODY_MEMORY, TEXT_MAX_BYTES, TEXT_TOTAL_BYTES
from releasectl import Releases
from search_index_cache import MAX_BYTES
from search_preferences import CACHE
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
OFFICE = runpy.run_path(str(ROOT/'scripts/verify-office-search.py'))
INDEX, LOCATIONS, SESSION = (OFFICE[key] for key in ('INDEX', 'LOCATIONS', 'SESSION'))
ALL = INDEX['ALL']
PLAIN_COUNT = 2304
OFFICE_COUNT = 36
EARLY = 'A Plain 0000.txt'
TAIL = 'A Plain 2303.txt'
LAST_REPORT = 'B Report 0035.docx'
QUERY = 'tide archive'
CAPACITY_QUERY = 'body capacity marker'


def prepare(home):
    for site in ('Desktop', 'Documents', 'Downloads'):
        (home/site).mkdir(parents=True)
    documents = home/'Documents'
    filler = (b'ordinary shipping dispatch.\n' * 320)[:8100] + b'\n'
    for index in range(PLAIN_COUNT):
        path = documents/f'A Plain {index:04d}.txt'
        suffix = (QUERY+'\n').encode() if path.name in (EARLY, TAIL) else b''
        path.write_bytes(filler + suffix)
    main = 'word/features.xml'
    content_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'
    for index in range(OFFICE_COUNT):
        name = f'B Report {index:04d}.docx'
        body = 'ordinary registered statement' if name != LAST_REPORT else QUERY+' silver estuary'
        OFFICE['package'](documents/name, main, content_type,
                          {main: OFFICE['word'](f'<w:p><w:r><w:t>{body}</w:t></w:r></w:p>')})
    return sum(path.stat().st_size for path in documents.glob('*.txt'))


def verify_memory_recovery(home, record):
    first, last = home/'A.txt', home/'Z.txt'
    first.write_text('plain glossary ' * 22)
    last.write_text('important docking note ' * 13)
    with patch('file_search_worker.MAX_BODY_MEMORY', 512):
        index = Index(home.parent, (home,), contents=True)
        try:
            while index.busy:
                index.advance()
            assert index.limited and not index.find('docking')[0]
            first.unlink()
            index.events()
            while index.busy:
                index.advance()
            assert [row['name'] for row in index.find('docking')[0]] == [last.name] and not index.limited
            record('deleting retained text frees memory and retries a body skipped for capacity')
        finally:
            os.close(index.fd)


def verify_progress(home, record, product):
    documents = home/'Documents'
    python = sys.executable if product == ROOT else product/'.local/venv/bin/python'
    command = [python, str(product/'scripts/file_search_worker.py'), str(os.getpid()), str(home),
               'contents', str(documents)]
    started = time.monotonic()
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as worker:
        try:
            worker.stdin.write(json.dumps(dict(id=1, query=QUERY)).encode()+b'\n')
            updates, early_hit = [], False
            while True:
                remaining = started + 20 - time.monotonic()
                assert remaining > 0 and select.select([worker.stdout], [], [], remaining)[0]
                value = json.loads(worker.stdout.readline())
                names = {row['name'] for row in value['rows']}
                updates.append(value['indexed_files'])
                if not value['busy']:
                    assert names == {EARLY, TAIL, LAST_REPORT} and not value['limited']
                    break
                early_hit |= EARLY in names and LAST_REPORT not in names
            assert early_hit and updates == sorted(updates) and updates[-1] == PLAIN_COUNT+OFFICE_COUNT
            record('the worker streams an earlier hit while later plain and structured documents are still processing',
                   reports=len(updates), indexed=updates[-1], wall_ms=round((time.monotonic()-started)*1000))
        finally:
            worker.stdin.close()
            worker.wait(timeout=5)


def exercise(desk, home, profile, text_bytes, record, product):
    query, view = LOCATIONS['query'], LOCATIONS['search_view']
    preference, cache = profile/'config/file-search.json', profile/'state'/CACHE
    INDEX['keep_index'](desk, preference, True)
    started = time.monotonic()
    query(desk, '?? '+QUERY)

    def visible_progress():
        shell = INDEX['shell_state'](desk)
        names = {row['name'] for row in shell['filtered_catalog']}
        return shell['file_search']['busy'] and EARLY in names and LAST_REPORT not in names

    wait(visible_progress, 'an early body match visible before the last document is indexed')
    record('the Launcher displays partial body results while its worker is still indexing')

    state = view(desk, ALL, [EARLY, TAIL, LAST_REPORT])
    assert state['cache_saved'] and not state['cache_hits'] and not state['limited']
    names = INDEX['cache_names'](cache)
    assert len(names) == PLAIN_COUNT+OFFICE_COUNT and {EARLY, TAIL, LAST_REPORT} <= names
    pid = state['worker_pid']
    peak = next(line.split()[1] for line in (LOCATIONS['verify_worker'](pid, product)/'status').read_text().splitlines()
                if line.startswith('VmHWM:'))
    record('the real Launcher reaches past the old plain-text count and byte budgets and the old Office count',
           plain=PLAIN_COUNT, structured=OFFICE_COUNT, plain_input_bytes=text_bytes, peak_rss_kib=int(peak),
           wall_ms=round((time.monotonic()-started)*1000))

    INDEX['close_launcher'](desk, clear=False)
    started = time.monotonic()
    LOCATIONS['click_launcher'](desk)
    state = view(desk, ALL, [EARLY, TAIL, LAST_REPORT])
    assert state['cache_hits'] == len(names) and not state['cache_saved']
    record('all unchanged bodies are reused and revalidated when reopening the Launcher',
           cache_hits=state['cache_hits'], wall_ms=round((time.monotonic()-started)*1000))

    source = home/'Documents'/TAIL
    source.chmod(0)
    try:
        view(desk, ALL, [EARLY, LAST_REPORT])
        assert TAIL not in INDEX['cache_names'](cache)
    finally:
        source.chmod(0o600)
    view(desk, ALL, [EARLY, TAIL, LAST_REPORT])
    assert TAIL in INDEX['cache_names'](cache)
    record('permission revocation withdraws the late body from results and disk and restoring access reindexes it')


def prepare_capacity(home):
    documents = home/'Documents'
    for site in ('Desktop', 'Documents', 'Downloads'):
        (home/site).mkdir(parents=True)
    admitted = TEXT_TOTAL_BYTES // TEXT_MAX_BYTES
    files = [documents/f'Capacity {number:04d}.txt' for number in range(admitted + 1)]
    markers = set(files[admitted - 2:])
    for path in files:
        prefix = (CAPACITY_QUERY if path in markers else 'ordinary dispatch').encode() + b' '
        path.write_bytes(prefix + b'x' * (TEXT_MAX_BYTES - len(prefix) - 1) + b'\n')
    return files


def cache_measurement(cache):
    with cache.open() as stream:
        json.loads(next(stream))
        count = memory = 0
        for line in stream:
            _, _, _, body = json.loads(line)
            count += 1
            memory += sys.getsizeof(body)
    info = cache.stat()
    assert memory <= MAX_BODY_MEMORY and info.st_size <= MAX_BYTES and info.st_mode & 0o777 == 0o600
    return dict(cache_entries=count, cache_bytes=info.st_size, cached_text_memory_bytes=memory)


def exercise_capacity(desk, profile, files, record, product):
    preference, cache = profile/'config/file-search.json', profile/'state'/CACHE
    INDEX['keep_index'](desk, preference, True)
    started = time.monotonic()
    LOCATIONS['query'](desk, '?? '+CAPACITY_QUERY)
    admitted = len(files) - 1
    expected = [path.name for path in files[-3:]]
    limited = 'Search limits reached'
    view = LOCATIONS['search_view']
    worker_measurement = LOCATIONS['worker_measurement']
    state = view(desk, ALL, expected[:1], message=limited)
    assert state['limited'] and state['cache_saved'] and not state['cache_hits']
    pid = state['worker_pid']
    original = worker_measurement(pid, product)
    cached = cache_measurement(cache)
    assert cached['cache_entries'] == admitted - 1
    assert cached['cached_text_memory_bytes'] + sys.getsizeof('x' * (TEXT_MAX_BYTES - 1)) > MAX_BODY_MEMORY
    record('the shipped input and memory caps limit the Launcher without discarding the last retained match',
           files=len(files), input_bytes=len(files) * TEXT_MAX_BYTES, selected_input_limit_bytes=TEXT_TOTAL_BYTES,
           body_limit_bytes=MAX_BODY_MEMORY, cache_limit_bytes=MAX_BYTES, wall_ms=round((time.monotonic() - started) * 1000),
           **cached, worker=original)

    for removed, matches in zip(files[:2], (expected[:2], expected), strict=True):
        removed.unlink()
        still_limited = len(matches) < len(expected)
        state = view(desk, ALL, matches, message=limited if still_limited else '')
        sample = worker_measurement(pid, product)
        assert state['limited'] == still_limited and state['worker_pid'] == pid
        assert sample['start_ticks'] == original['start_ticks']
        assert cache_measurement(cache)['cache_entries'] == admitted - 1
        record('freeing capacity includes a previously omitted match in the original worker',
               matches=matches, limited=still_limited, worker=sample)

    INDEX['close_launcher'](desk, clear=False)
    assert not Path(f'/proc/{pid}').exists()
    LOCATIONS['click_launcher'](desk)
    state = view(desk, ALL, expected)
    assert not state['limited'] and state['cache_hits'] == admitted - 1 and not state['cache_saved']
    reopened = state['worker_pid']
    assert reopened != pid
    record('reopening reuses the bounded cache with both recovered matches',
           cache_hits=state['cache_hits'], worker=worker_measurement(reopened, product))
    INDEX['close_launcher'](desk)
    assert not Path(f'/proc/{reopened}').exists()
    record('closing the Launcher retires the replacement worker')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--capacity', action='store_true', help='exercise the shipped text budgets and in-place recovery')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='large-body-search-', dir=ROOT/'.local/verification'))
    run = base/'session'
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-large-body-search.py', 'scripts/verify-office-search.py', 'scripts/verify-search-locations.py',
               'scripts/verify-search-index.py', 'scripts/file_search_worker.py', 'scripts/search_index_cache.py',
               'scripts/document_search_extract.py', 'shell/file_search.py', 'shell/catalog_search.py')
    result = dict(passed=False, remote=args.remote_input, capacity=args.capacity, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name, **data):
        result['checks'].append(dict(name=name, passed=True, **data))
        print(name, data, flush=True)

    try:
        product, manifest, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = manifest
            for path in ('scripts/file_search_worker.py', 'scripts/search_index_cache.py'):
                assert hashlib.sha256((product/path).read_bytes()).hexdigest() == result['source_sha256'][path]
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        if not args.capacity:
            with tempfile.TemporaryDirectory(prefix='memory-fixture-', dir=base) as directory:
                verify_memory_recovery(Path(directory), record)
        with tempfile.TemporaryDirectory(prefix='large-body-fixture-', dir=base) as directory:
            fixture = Path(directory)
            home, profile = fixture/'home', fixture/'profile'
            if args.capacity:
                files = prepare_capacity(home)
            else:
                text_bytes = prepare(home)
                verify_progress(home, record, product)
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
                            exercise_capacity(desk, profile, files, record, product)
                        else:
                            exercise(desk, home, profile, text_bytes, record, product)
                    finally:
                        if remote:
                            remote.close(control)
            assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        if manifest:
            result['sealed_after_run'] = Releases(Path(args.installed_bundle[0])).validate(manifest['name']) == (product, manifest)
            assert result['sealed_after_run']
        record('the isolated sessions and fixtures were removed with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
