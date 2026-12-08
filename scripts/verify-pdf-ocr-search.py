#!/usr/bin/env python3
"""Verify bounded OCR in the real Launcher and its private document index."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
from unittest.mock import patch

from capture import capture
from control_client import ControlClient
from file_search_worker import Index, OCR_MAX_FILES, OcrBudget, read_structured_document
from ocr_runtime import has_orientation, verify
from pdf_search_extract import load_pdfium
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
BATCH = {f'X Batch scan {number:02d}.pdf' for number in range(OCR_MAX_FILES - 2)}

RENDER = """
from pathlib import Path
import sys

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QFont, QGuiApplication, QImage, QPainter, QPdfWriter, QTransform

app = QGuiApplication(['render-scans', '-platform', 'offscreen'])
home = Path(sys.argv[1])
raster_pages = ('INDEX COVER', 'WINTER MAP REFERENCE', 'MOUNTAIN PASS', 'EXPEDITION LEDGER')
batch = tuple(('Documents/'+name, (('', 'AMBER SHIPPING LEDGER'),)) for name in sys.argv[2:])
for filename, pages in (
    ('Documents/Scanned report.pdf', tuple(('', text) for text in ('RECEIPT COVER', 'GLACIER RECEIPT ATLAS'))),
    ('Documents/Mixed harbor register.pdf',
     (('Waterfront manifest', ''), ('', ''), ('', 'WINTER MAP REFERENCE'),
      ('Nearshore map index', 'ILLUSTRATION ONLY'), ('Public edition', ''))),
    ('Downloads/Deferred coastal register.pdf', (('Coastal register', ''), ('', 'SILVER TIDE TABLE'))),
    ('Chinese.pdf', (('', '北方仓库收货记录'),)),
    ('Four pages.pdf', tuple(('', text) for text in raster_pages)),
    ('Long mixed.pdf', tuple(('', text) for text in raster_pages) + (('Harbor appendix', ''),)),
    ('Priority mixed.pdf',
     (('Catalog alpha', 'AMBER WHARF TRAIL'), ('Catalog beta', 'COPPER HARVEST LIST'),
      ('Catalog gamma', 'FIFTH BERTH NOTE'), ('', 'PRIORITY SCAN PAGE'))),
    ('Replacement.pdf', (('', 'FRESH COASTAL SURVEY'),)),
    *batch,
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

writer = QPdfWriter(str(home/'Invisible overlay.pdf'))
writer.setResolution(72)
pdf = QPainter(writer)
image = QImage(1040, 360, QImage.Format.Format_RGB32)
image.fill(Qt.GlobalColor.white)
painter = QPainter(image)
font = QFont('DejaVu Sans')
font.setBold(True)
font.setPixelSize(40)
painter.setFont(font)
painter.drawText(40, 100, 'HARBOR NOTE')
painter.drawText(40, 190, 'REDACTED LEDGER')
painter.drawText(40, 300, 'SILVER QUAY')
assert painter.end()
pdf.drawImage(QRect(20, 22, 520, 180), image)
pdf.fillRect(QRect(24, 96, 504, 34), Qt.GlobalColor.black)
font.setPixelSize(20)
pdf.setFont(font)
pdf.setOpacity(0.003)
pdf.drawText(40, 72, 'HARBOR NOTE')
assert pdf.end()

sample = QImage(1100, 950, QImage.Format.Format_RGB32)
sample.fill(Qt.GlobalColor.white)
painter = QPainter(sample)
font = QFont('DejaVu Sans')
font.setPixelSize(38)
painter.setFont(font)
for index, line in enumerate((
    'Cobalt harbor dispatch', 'Bring the blue crates to the harbor.',
    'Several workers unload the freight.', 'Keep each carton close to the dock.',
    'Take the receipt to the station.', 'The autumn weather remains clear.',
    'Leave the packages near the gate.', 'The vessel departs before sunset.',
    'The quartermaster logs each package.', 'Water and supplies arrive on time.',
    'Report issues to the shift manager.', 'The crew checks the second manifest.',
    'Every carton has a matching label.', 'Bring the form to the office.',
)):
    painter.drawText(44, 80+index*56, line)
assert painter.end()
for rotation in (0, 90, 180, 270):
    writer = QPdfWriter(str(home/f'Raster {rotation}.pdf'))
    writer.setResolution(72)
    pdf = QPainter(writer)
    rotated = sample.transformed(QTransform().rotate(rotation))
    pdf.drawImage(QRect(24, 90, rotated.width()//2, rotated.height()//2), rotated)
    assert pdf.end()
"""


def prepare_rotations(home):
    pdfium = load_pdfium()

    def rotate(source, target, index, angle):
        with pdfium.PdfDocument(source) as document, closing(document[index]) as page:
            page.set_rotation(angle)
            document.save(target)

    mixed = home/'Documents'/MIXED
    rotate(mixed.read_bytes(), mixed, 3, 90)
    scan = (home/'Replacement.pdf').read_bytes()
    for angle in (90, 180, 270):
        rotate(scan, home/f'Tagged {angle}.pdf', 0, angle)
    rotate(home/'Chinese.pdf', home/'Tagged Chinese.pdf', 0, 180)
    rotate(home/'Raster 270.pdf', home/'Corrected.pdf', 0, 90)


def verify_rotation(home, record):
    accept = lambda name: read_structured_document((home/name).read_bytes(), 'pdf', OcrBudget())
    assert all(accept(f'Tagged {angle}.pdf') == ('fresh coastal survey', False) for angle in (90, 180, 270))
    assert accept('Tagged Chinese.pdf') == ('北方仓库收货记录', False)
    record('all right-angle PDF page tags preserve searchable text in sparse scans')

    baseline, limited = accept('Raster 0.pdf')
    assert 'cobalt harbor dispatch' in baseline and not limited
    for angle in (90, 180, 270):
        body, limited = accept(f'Raster {angle}.pdf')
        assert 'cobalt harbor dispatch' in body and 'the crew checks the second manifest' in body and not limited, angle
    corrected, limited = accept('Corrected.pdf')
    assert corrected == baseline and not limited
    record('rotated raster text is recovered and an already-correct display rotation stays upright')


def verify_limits(home, record):
    data = (home/'Documents'/SCAN).read_bytes()
    assert read_structured_document(data, 'pdf') == ('', False)
    assert read_structured_document(data, 'pdf', OcrBudget()) == ('receipt cover '+TERMS, False)
    chinese = (home/'Chinese.pdf').read_bytes()
    assert read_structured_document(chinese, 'pdf', OcrBudget()) == ('北方仓库收货记录', False)
    with patch('file_search_worker.OCR_MAX_FILES', 2):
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
        'waterfront manifest winter map reference nearshore map index illustration only public edition', False)
    record('OCR joins same-page image text with selectable text and preserves page order')

    overlay = (home/'Invisible overlay.pdf').read_bytes()
    assert read_structured_document(overlay, 'pdf') == ('harbor note', False)
    assert read_structured_document(overlay, 'pdf', OcrBudget()) == ('harbor note silver quay', False)
    record('searchable overlay text appears once and raster text behind an opaque cover stays hidden')

    priority = (home/'Priority mixed.pdf').read_bytes()
    assert read_structured_document(priority, 'pdf', OcrBudget()) == (
        'catalog alpha amber wharf trail catalog beta copper harvest list catalog gamma priority scan page', True)
    record('scan-only pages have priority when mixed pages fill the budget, and usable partial OCR remains searchable')

    with patch('file_search_worker.OCR_TIMEOUT', 0.001):
        assert read_structured_document(mixed, 'pdf', OcrBudget()) == (native, True)
    long_mixed = (home/'Long mixed.pdf').read_bytes()
    assert read_structured_document(long_mixed, 'pdf', OcrBudget()) == ('harbor appendix', True)
    record('OCR timeout and scan-page overflow preserve the independently extracted text layer')

    with patch('file_search_worker.OCR_TOTAL_SECONDS', 0.001):
        budget = OcrBudget()
    assert read_structured_document(mixed, 'pdf', budget) == (native, True)
    assert not budget.available and budget.remaining == OCR_MAX_FILES-1
    record('the cumulative deadline limits OCR before the document quota is exhausted')


def verify_queue(base, source, record):
    home = base/'queue-fixture'
    documents = home/'Documents'
    documents.mkdir(parents=True)
    first, later = documents/'First.pdf', documents/'Second.pdf'
    data = (source/'Downloads'/DEFERRED).read_bytes()
    first.write_bytes(data)
    later.write_bytes(data)
    index = Index(home, (documents,), contents=True)
    try:
        contents = index.contents
        while index.busy and (contents.refresh or contents.pending):
            index.advance()
        assert len(contents.pending_ocr) == 2 and contents.ocr.remaining == OCR_MAX_FILES
        assert {row['name'] for row in index.find('coastal register')[0]} == {first.name, later.name}
        first.chmod(0)
        index.advance()
        assert contents.ocr.remaining == OCR_MAX_FILES and len(contents.pending_ocr) == 1
        index.events()
        while index.busy:
            index.advance()
        assert [row['name'] for row in index.find('silver tide table')[0]] == [later.name]
        record('a queued file is revalidated before OCR and permission withdrawal does not spend the budget')
    finally:
        first.chmod(0o600)
        os.close(index.fd)


def exercise(desk, home, profile, signature, record):
    query, results = LOCATIONS['query'], LOCATIONS['search_view']
    content = lambda: INDEX['shell_state'](desk)['content_open']
    source = home/'Documents'/SCAN
    cache = profile/'state'/CACHE
    complete = {SCAN, PLAIN, MIXED} | BATCH

    def active_ocr_child():
        pid = INDEX['shell_state'](desk)['file_search']['worker_pid']
        if pid:
            try:
                children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
                for child in children:
                    command = Path(f'/proc/{child}/cmdline').read_bytes().split(b'\0')
                    if b'pdf-ocr' in command:
                        return pid, child
            except FileNotFoundError:
                pass

    def stopped(child):
        try:
            state = Path(f'/proc/{child}/stat').read_text().rsplit(')', 1)[1].split()[0]
            return state == 'Z'
        except FileNotFoundError:
            return True

    query(desk, '?? '+TERMS)
    index_pid, child = wait(active_ocr_child, 'live OCR process belonging to the Launcher worker')
    INDEX['close_launcher'](desk, clear=False)
    wait(lambda: not Path(f'/proc/{index_pid}').exists() and stopped(child), 'OCR stops with the original worker')
    assert not cache.exists()
    record('closing the Launcher during active OCR stops both owned processes')

    INDEX['keep_index'](desk, profile/'config/file-search.json', True)
    started = time.monotonic()
    query(desk, '?? '+TERMS)

    def text_first():
        shell = INDEX['shell_state'](desk)
        return (shell['file_search']['busy']
                and {row['name'] for row in shell['filtered_catalog']} == {PLAIN})

    wait(text_first, 'plain result visible while image recognition is pending')
    record('the real Launcher finds ordinary text while the scanned documents are still pending')

    state = results(desk, ALL, [SCAN, PLAIN])
    assert state['cache_saved'] and state['limited']
    with cache.open() as stored:
        header = json.loads(stored.readline())
        assert header['ocr_runtime'] == signature and header['version'] == 9
    assert INDEX['cache_names'](cache) == complete
    record('the actual Launcher blends scan OCR with UTF-8 text and saves a private runtime-bound index',
           recognized=len(complete)-1, settled_ms=round((time.monotonic()-started)*1000))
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
    change_body('nearshore map index illustration only', [MIXED])
    change_body('amber shipping ledger', BATCH)
    state = change_body('coastal register', [DEFERRED])
    assert state['limited']
    change_body('silver tide table', [])
    assert INDEX['cache_names'](cache) == complete
    record('one worker recognizes eight PDFs and keeps the ninth searchable by its text layer when capacity runs out')

    INDEX['close_launcher'](desk, clear=False)
    LOCATIONS['click_launcher'](desk)
    state = results(desk, ALL, [DEFERRED])
    assert state['cache_hits'] == len(complete) and state['cache_saved'] and not state['limited']
    assert INDEX['cache_names'](cache) == complete | {DEFERRED}
    record('a fresh worker reuses complete OCR text and retries the document skipped by the earlier worker')

    priority = home/'Documents/Priority mixed.pdf'
    (home/priority.name).replace(priority)
    query(desk, '?? priority scan page')
    state = results(desk, ALL, [priority.name])
    assert state['limited'] and priority.name not in INDEX['cache_names'](cache)
    priority.unlink()
    results(desk, ALL, [])
    record('the Launcher keeps useful OCR from an over-budget mixed PDF without caching an incomplete body')

    rotated = home/'Downloads/Raster 90.pdf'
    (home/rotated.name).replace(rotated)
    query(desk, '?? cobalt harbor dispatch')
    state = results(desk, ALL, [rotated.name])
    assert not state['limited'] and rotated.name in INDEX['cache_names'](cache)
    rotated.unlink()
    results(desk, ALL, [])
    record('the real Launcher searches and caches an untagged rotated raster and withdraws the hit after deletion')

    INDEX['close_launcher'](desk, clear=False)
    with cache.open() as stored:
        header, *entries = map(json.loads, stored)
    header['version'] = 6
    for entry in entries:
        if entry[1] == MIXED:
            entry[3] = 'waterfront manifest winter map reference nearshore map index public edition'
        elif entry[1] == DEFERRED:
            entry[3] = 'coastal register'
    cache.write_text(''.join(json.dumps(row, ensure_ascii=True)+'\n' for row in (header, *entries)))
    query(desk, '?? illustration only')
    state = results(desk, ALL, [MIXED])
    assert state['cache_hits'] == 0 and state['cache_saved']
    record('the previous cache format is rebuilt to recover same-page image text')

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
    runtime, signature = verify()
    assert has_orientation(runtime), 'Run scripts/bootstrap-ocr.sh to prepare the orientation model'
    base = Path(tempfile.mkdtemp(prefix='pdf-ocr-search-', dir=ROOT/'.local/verification'))
    home, profile, run = (base/key for key in ('home', 'profile', 'session'))
    for location in ('Desktop', 'Documents', 'Downloads'):
        (home/location).mkdir(parents=True, mode=0o700)
    (home/'Documents'/PLAIN).write_text('The glacier receipt atlas is filed under G.\n')
    subprocess.run([str(ROOT/'.local/venv/bin/python'), '-c', RENDER, str(home), *sorted(BATCH)],
                   check=True, capture_output=True, timeout=10)
    prepare_rotations(home)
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
               'dependencies/ocr/runtime.sha256', 'dependencies/ocr/orientation.sha256',
               'dependencies/preview/source.json')
    result = dict(passed=False, remote=args.remote_input, ocr_runtime=signature, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        verify_limits(home, record)
        verify_rotation(home, record)
        verify_queue(base, home, record)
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
