#!/usr/bin/env python3
"""Verify bounded OCR in the real Launcher and its private document index."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
from unittest.mock import patch

from capture import capture
from control_client import ControlClient
from file_search_worker import OcrBudget, read_structured_document
from ocr_runtime import verify
from search_preferences import CACHE
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PDF = runpy.run_path(str(ROOT/'scripts/verify-pdf-search.py'))
INDEX, LOCATIONS, SESSION = (PDF[key] for key in ('INDEX', 'LOCATIONS', 'SESSION'))
ALL = PDF['ALL']
SCAN, PLAIN = 'Scanned report.pdf', 'Plain briefing.txt'
TERMS = 'glacier receipt atlas'
MIXED, DEFERRED = 'Mixed harbor register.pdf', 'Deferred coastal register.pdf'

RENDER = """
from pathlib import Path
import sys

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QFont, QGuiApplication, QImage, QPainter, QPdfWriter

app = QGuiApplication(['render-scans', '-platform', 'offscreen'])
home = Path(sys.argv[1])
raster_pages = ('INDEX COVER', 'WINTER MAP REFERENCE', 'MOUNTAIN PASS', 'EXPEDITION LEDGER')
for filename, pages in (
    ('Documents/Scanned report.pdf', tuple(('', text) for text in ('RECEIPT COVER', 'GLACIER RECEIPT ATLAS'))),
    ('Documents/Mixed harbor register.pdf',
     (('Waterfront manifest', ''), ('', ''), ('', 'WINTER MAP REFERENCE'),
      ('Nearshore map index', 'ILLUSTRATION ONLY'), ('Public edition', ''))),
    ('Downloads/Deferred coastal register.pdf', (('Coastal register', ''), ('', 'SILVER TIDE TABLE'))),
    ('Chinese.pdf', (('', '北方仓库收货记录'),)),
    ('Four pages.pdf', tuple(('', text) for text in raster_pages)),
    ('Long mixed.pdf', tuple(('', text) for text in raster_pages) + (('Harbor appendix', ''),)),
    ('Replacement.pdf', (('', 'FRESH COASTAL SURVEY'),)),
):
    writer = QPdfWriter(str(home/filename))
    writer.setResolution(72)
    pdf = QPainter(writer)
    pdf.setFont(QFont('DejaVu Sans', 16))
    for index, (selectable, text) in enumerate(pages):
        if index:
            assert writer.newPage()
        if selectable:
            pdf.drawText(40, 72, selectable)
        if not text:
            if not selectable:
                pdf.drawRect(40, 120, 240, 140)
            continue
        image = QImage(1100, 360, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.white)
        painter = QPainter(image)
        font = QFont('Noto Sans CJK SC' if not text.isascii() else 'DejaVu Sans')
        font.setPixelSize(62)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(40, 170, text)
        assert painter.end()
        pdf.drawImage(QRect(20, 120, 520, 170), image)
    assert pdf.end()
"""


def verify_limits(home, record):
    data = (home/'Documents'/SCAN).read_bytes()
    assert read_structured_document(data, 'pdf') == ('', False)
    assert read_structured_document(data, 'pdf', OcrBudget()) == ('receipt cover '+TERMS, False)
    chinese = (home/'Chinese.pdf').read_bytes()
    assert read_structured_document(chinese, 'pdf', OcrBudget()) == ('北方仓库收货记录', False)
    budget = OcrBudget()
    assert read_structured_document((home/'Four pages.pdf').read_bytes(), 'pdf', budget) == ('', True)
    record('image-only PDFs are searchable on later pages and Simplified Chinese terms survive OCR word spacing')

    with patch('file_search_worker.OCR_TIMEOUT', 0.001):
        assert read_structured_document(data, 'pdf', budget) == ('', True)
    assert read_structured_document(chinese, 'pdf', budget) == ('北方仓库收货记录', False)
    assert read_structured_document(data, 'pdf', budget) == ('', True)
    record('OCR deadline and scan-count limits report truncation and a later child recovers after a timeout')

    mixed = (home/'Documents'/MIXED).read_bytes()
    native = 'waterfront manifest nearshore map index public edition'
    assert read_structured_document(mixed, 'pdf') == (native, False)
    assert read_structured_document(mixed, 'pdf', OcrBudget()) == (
        'waterfront manifest winter map reference nearshore map index public edition', False)
    record('the page budget counts only image-only pages and preserves selectable text and source page order')

    with patch('file_search_worker.OCR_TIMEOUT', 0.001):
        assert read_structured_document(mixed, 'pdf', OcrBudget()) == (native, True)
    long_mixed = (home/'Long mixed.pdf').read_bytes()
    assert read_structured_document(long_mixed, 'pdf', OcrBudget()) == ('harbor appendix', True)
    record('OCR timeout and scan-page overflow preserve the independently extracted text layer')


def exercise(desk, home, profile, signature, record):
    query, results = LOCATIONS['query'], LOCATIONS['search_view']
    content = lambda: INDEX['shell_state'](desk)['content_open']
    source = home/'Documents'/SCAN
    cache = profile/'state'/CACHE
    INDEX['keep_index'](desk, profile/'config/file-search.json', True)
    query(desk, '?? '+TERMS)
    state = results(desk, ALL, [SCAN, PLAIN])
    assert state['cache_saved'] and state['limited']
    with cache.open() as stored:
        header = json.loads(stored.readline())
        assert header['ocr_runtime'] == signature and header['version'] == 6
    assert INDEX['cache_names'](cache) == {SCAN, PLAIN, MIXED}
    record('the actual Launcher blends scan OCR with UTF-8 text and saves a private runtime-bound index')
    time.sleep(.15)
    session = desk.session
    capture(session['display'], session['xauthority'], desk.run/'scan-search.png', session['host_window'])

    original = state['worker_pid']

    def change_body(terms, expected):
        request = INDEX['shell_state'](desk)['file_search']['request']
        desk.send('key', 'Home', 'Right', 'Right', 'shift+End')
        desk.send('type', '--clearmodifiers', '--', ' '+terms)
        wait(lambda: INDEX['shell_state'](desk)['file_search']['request'] >=
             request + sum(not c.isspace() for c in terms), 'new terms delivered with OCR worker retained')
        update = results(desk, ALL, expected)
        assert update['worker_pid'] == original
        return update

    change_body('waterfront manifest winter map reference', [MIXED])
    change_body('illustration only', [])
    state = change_body('coastal register', [DEFERRED])
    assert state['limited']
    change_body('silver tide table', [])
    assert INDEX['cache_names'](cache) == {SCAN, PLAIN, MIXED}
    record('mixed pages contribute both kinds of text and an exhausted OCR budget keeps uncached text-layer hits')

    INDEX['close_launcher'](desk, clear=False)
    LOCATIONS['click_launcher'](desk)
    state = results(desk, ALL, [DEFERRED])
    assert state['cache_hits'] == 3 and state['cache_saved'] and not state['limited']
    assert INDEX['cache_names'](cache) == {SCAN, PLAIN, MIXED, DEFERRED}
    record('a fresh worker reuses complete OCR text and retries the document skipped by the earlier worker')

    INDEX['close_launcher'](desk, clear=False)
    with cache.open() as stored:
        header, *entries = map(json.loads, stored)
    header['version'] = 5
    for entry in entries:
        if entry[1] == MIXED:
            entry[3] = 'waterfront manifest nearshore map index public edition'
        elif entry[1] == DEFERRED:
            entry[3] = 'coastal register'
    cache.write_text(''.join(json.dumps(row, ensure_ascii=True)+'\n' for row in (header, *entries)))
    query(desk, '?? winter map reference')
    state = results(desk, ALL, [MIXED])
    assert state['cache_hits'] == 0 and state['cache_saved']
    record('a prior cache containing only selectable text for a mixed PDF is rebuilt automatically')

    mixed = home/'Documents'/MIXED
    desk.send('key', 'Return')

    def ready():
        item = content()
        selected = item['selected']
        if (item['files'] == str(mixed) and selected >= 0
                and item['handlers'][selected]['desktop_id'] == PDF['HANDLER']+'.desktop'
                and item.get('ui', {}).get('open', {}).get('enabled')):
            return item['ui']['open']

    action = wait(ready, 'scan confirmation with the PDF handler')
    dialog = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'] == 'Luma Search Open With' and w['visible'] and w['buffer']), None),
                  'actual confirmation window')
    assert not desk.window(PDF['HANDLER'])
    desk.click(dialog, action)
    reader = wait(lambda: desk.window(PDF['HANDLER']), 'real PDF handler maps')
    assert reader['title'] == hashlib.sha256(mixed.read_bytes()).hexdigest()
    wait(lambda: not content()['request'], 'confirmation completed')
    record('opening an OCR match in a mixed document hands its unchanged PDF to the MIME handler after confirmation')

    query(desk, '?? '+TERMS)
    results(desk, ALL, [SCAN, PLAIN])
    (home/'Replacement.pdf').replace(source)
    results(desk, ALL, [PLAIN])
    query(desk, '?? fresh coastal survey')
    results(desk, ALL, [SCAN])
    source.chmod(0)
    try:
        results(desk, ALL, [])
        assert SCAN not in INDEX['cache_names'](cache)
    finally:
        source.chmod(0o600)
    record('replacing an indexed scan updates its matches and permission revocation removes its cached text')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    _, signature = verify()
    base = Path(tempfile.mkdtemp(prefix='pdf-ocr-search-', dir=ROOT/'.local/verification'))
    home, profile, run = (base/key for key in ('home', 'profile', 'session'))
    for location in ('Desktop', 'Documents', 'Downloads'):
        (home/location).mkdir(parents=True, mode=0o700)
    (home/'Documents'/PLAIN).write_text('The glacier receipt atlas is filed under G.\n')
    subprocess.run([str(ROOT/'.local/venv/bin/python'), '-c', RENDER, str(home)],
                   check=True, capture_output=True, timeout=10)
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-pdf-ocr-search.py', 'scripts/verify-pdf-search.py',
               'scripts/verify-search-index.py', 'scripts/pdf_search_ocr.py', 'scripts/ocr_runtime.py',
               'scripts/bootstrap-ocr.sh', 'scripts/file_search_worker.py', 'scripts/document_search_extract.py',
               'scripts/pdf_search_extract.py', 'scripts/search_index_cache.py', 'shell/file_search.py',
               'dependencies/ocr/packages.txt', 'dependencies/ocr/packages.sha256',
               'dependencies/ocr/runtime.sha256', 'dependencies/preview/source.json')
    result = dict(passed=False, remote=args.remote_input, ocr_runtime=signature, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        verify_limits(home, record)
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            PDF['install_reader'](base, profile)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), home, profile, signature, record)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the isolated session stopped and the reference display was untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
