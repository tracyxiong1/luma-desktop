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
from file_search_worker import Index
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


def verify_progress(home, record):
    documents = home/'Documents'
    command = [sys.executable, str(ROOT/'scripts/file_search_worker.py'), str(os.getpid()), str(home),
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


def exercise(desk, home, profile, text_bytes, record):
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
    peak = next(line.split()[1] for line in Path(f'/proc/{pid}/status').read_text().splitlines()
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='large-body-search-', dir=ROOT/'.local/verification'))
    run = base/'session'
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-large-body-search.py', 'scripts/verify-office-search.py',
               'scripts/verify-search-index.py', 'scripts/file_search_worker.py', 'scripts/search_index_cache.py',
               'scripts/document_search_extract.py', 'shell/file_search.py', 'shell/catalog_search.py')
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name, **data):
        result['checks'].append(dict(name=name, passed=True, **data))
        print(name, data, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='memory-fixture-', dir=base) as directory:
            verify_memory_recovery(Path(directory), record)
        with tempfile.TemporaryDirectory(prefix='large-body-fixture-', dir=base) as directory:
            fixture = Path(directory)
            home, profile = fixture/'home', fixture/'profile'
            text_bytes = prepare(home)
            verify_progress(home, record)
            lease = SessionProfile(profile)
            try:
                (profile/'config/user-dirs.dirs').write_text(
                    'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
            finally:
                lease.close()
            with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
                result['compositor_sha256'] = session['compositor_build']['sha256']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), home, profile, text_bytes, record)
                    finally:
                        if remote:
                            remote.close(control)
            assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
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
