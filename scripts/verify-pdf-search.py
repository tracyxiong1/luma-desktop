#!/usr/bin/env python3
"""Exercise real PDF body search, invalidation and a confirmed MIME-handler open."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
from unittest.mock import patch

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from file_search_worker import read_structured_document
from search_preferences import CACHE
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
INDEX = runpy.run_path(str(ROOT/'scripts/verify-search-index.py'))
LOCATIONS = INDEX['LOCATIONS']
SESSION = INDEX['SESSION']
HANDLER = 'org.example.PdfSearchReader'
ALL = INDEX['ALL']
BODY = 'Velvet Cómpass Glyph'
TERMS = 'velvet compass glyph'
PDF = 'Atlas Archive.PDF'
PLAIN = 'Separate text.txt'


def make_fixtures(home):
    documents = home/'Documents'
    code = """import os, sys
from pathlib import Path
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtGui import QFont, QGuiApplication, QPainter, QPdfWriter
app = QGuiApplication([])
root = Path(sys.argv[1])
extra = sys.argv[2]

def make(name, pages):
    writer = QPdfWriter(str(root/name))
    writer.setResolution(72)
    painter = QPainter(writer)
    painter.setFont(QFont('sans', 16))
    for i, text in enumerate(pages):
        if i:
            assert writer.newPage()
        if text:
            painter.drawText(36, 72, text)
        else:
            painter.drawRect(36, 72, 300, 300)
    assert painter.end()

make('Atlas Archive.PDF', ('Cover sheet', extra))
make('Long.pdf', tuple([extra]*25))
make('Drawing.pdf', ('',))
"""
    subprocess.run([str(ROOT/'.local/venv/bin/python'), '-c', code, str(documents), BODY],
                   check=True, capture_output=True, timeout=10)
    data = (documents/PDF).read_bytes()
    (documents/'Malformed.pdf').write_bytes(b'%PDF-1.7\n'+BODY.encode())
    (documents/'Plain-disguised.pdf').write_text(BODY)
    (documents/'Too large.pdf').write_bytes(data + bytes(2*1024*1024))
    (documents/'.Hidden.pdf').write_bytes(data)
    private = documents/'Private.pdf'
    private.write_bytes(data)
    private.chmod(0)
    outside = home/'Outside.pdf'
    outside.write_bytes(data)
    (documents/'Link.pdf').symlink_to(outside)
    (documents/PLAIN).write_text('Velvet compass in a plain UTF-8 document.')
    return private


def install_reader(base, profile, *, app_id=HANDLER, mime_types=('application/pdf',), prefix=b'%PDF-'):
    reader = base/'pdf-reader.py'
    reader.write_text(f"""import hashlib, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT/'scripts')!r})
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtWidgets import QApplication, QLabel
source = Path(sys.argv[1])
data = source.read_bytes()
assert data.startswith({prefix!r})
app = QApplication([sys.argv[0]])
app.setDesktopFileName({app_id!r})
window = QLabel(source.name)
window.setWindowTitle(hashlib.sha256(data).hexdigest())
window.resize(400, 200)
window.show()
raise SystemExit(app.exec())
""")
    files = read_entry('org.luma.Files.desktop', profile/'data/applications/org.luma.Files.desktop',
                       os.environ).argv(os.environ)
    entry = install_fixture_entry(profile/'data', app_id+'.desktop', 'Search Test Reader',
                                  files[:-1] + [str(reader)], app_ids=[app_id])
    entry.write_text('\n'.join(line + ' %f' if line.startswith('Exec=') else line
                               for line in entry.read_text().splitlines()) + '\nMimeType='+';'.join(mime_types)+';\n')
    defaults = ''.join(f'{mime}={app_id}.desktop;\n' for mime in mime_types)
    (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+defaults)


def exercise(desk, home, profile, record):
    query, search_view = LOCATIONS['query'], LOCATIONS['search_view']
    source = home/'Documents'/PDF

    def snapshot():
        return INDEX['shell_state'](desk)

    query(desk, '? atlas archive')
    search_view(desk, ALL, [PDF])
    query(desk, '?? velvet compass')
    state = search_view(desk, ALL, [PDF, PLAIN])
    assert state['limited']
    record('body search extracts text from the second PDF page and retains UTF-8 matches while excluding invalid and out-of-scope PDFs')

    query(desk, '?? '+TERMS)
    search_view(desk, ALL, [PDF])
    wait(lambda: snapshot()['switcher_ui']['catalog_actions']['result'], 'real PDF result')
    time.sleep(.15)
    session = desk.session
    capture(session['display'], session['xauthority'], desk.run/'pdf-search.png', session['host_window'])

    moved = home/'Downloads/Relocated.pdf'
    source.rename(moved)
    search_view(desk, ALL, [moved.name])
    assert snapshot()['filtered_catalog'][0]['detail'] == 'Downloads'
    desk.send('keydown', 'Return')
    original = moved.read_bytes()
    moved.write_bytes(b'%PDF-1.7\nMalformed replacement')
    search_view(desk, ALL, [])
    desk.send('keyup', 'Return')
    assert not snapshot()['content_open']['request']
    moved.write_bytes(original)
    search_view(desk, ALL, [moved.name])
    record('a moved PDF keeps its search hit and a malformed replacement retires both the hit and its held selection')

    desk.send('key', 'Return')
    def prepared():
        content = snapshot()['content_open']
        selected = content['selected']
        if (content['files'] == str(moved) and selected >= 0
                and content['handlers'][selected]['desktop_id'] == HANDLER+'.desktop'
                and content.get('ui', {}).get('open', {}).get('enabled')):
            return content['ui']['open']
    action = wait(prepared, 'original PDF and its actual default MIME handler')
    dialog = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'] == 'Luma Search Open With' and w['visible'] and w['buffer']), None),
                  'real PDF confirmation window')
    assert not desk.window(HANDLER)
    desk.click(dialog, action)
    reader = wait(lambda: desk.window(HANDLER), 'mapped fixture PDF reader')
    assert reader['title'] == hashlib.sha256(original).hexdigest()
    wait(lambda: not snapshot()['content_open']['request'], 'confirmed open completed')
    record('Open With hands the exact PDF bytes to the registered application/pdf handler')

    INDEX['keep_index'](desk, profile/'config/file-search.json', True)
    query(desk, '?? '+TERMS)
    search_view(desk, ALL, [moved.name])
    cache = profile/'state'/CACHE
    assert moved.name in INDEX['cache_names'](cache)
    INDEX['close_launcher'](desk, clear=False)
    LOCATIONS['click_launcher'](desk)
    state = search_view(desk, ALL, [moved.name])
    assert state['cache_hits'] >= 2 and not state['cache_saved']
    INDEX['close_launcher'](desk)
    record('the opt-in persistent index reuses the verified PDF body on Launcher reopen')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'pdf-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    for location in ('Desktop', 'Documents', 'Downloads'):
        (home/location).mkdir(parents=True, mode=0o700)
    private = make_fixtures(home)
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-pdf-search.py', 'scripts/verify-search-index.py', 'scripts/file_search_worker.py',
               'scripts/pdf_search_extract.py', 'scripts/document_search_extract.py',
               'scripts/search_index_cache.py', 'scripts/preview_runtime.py',
               'dependencies/preview/source.json', 'shell/main.py', 'shell/file_search.py', 'shell/Shell.qml')
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        documents = home/'Documents'
        for name in ('Malformed.pdf', 'Plain-disguised.pdf', 'Drawing.pdf'):
            assert read_structured_document((documents/name).read_bytes(), 'pdf') == ('', False), name
        assert read_structured_document((documents/'Long.pdf').read_bytes(), 'pdf') == ('', True)
        data = (documents/PDF).read_bytes()
        with patch('file_search_worker.DOCUMENT_TIMEOUT', 0.001):
            assert read_structured_document(data, 'pdf') == ('', True)
        assert read_structured_document(data, 'pdf') == ('cover sheet '+TERMS, False)
        record('the actual extractor reports the page budget and forced deadline, and a fresh child recovers')

        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            install_reader(base, profile)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), home, profile, record)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the isolated session shuts down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        private.chmod(0o600)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
