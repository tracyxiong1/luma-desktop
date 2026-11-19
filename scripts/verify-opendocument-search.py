#!/usr/bin/env python3
"""Exercise ODF text extraction and the real Launcher and MIME-handler flow."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from capture import capture
from control_client import ControlClient
from file_search_worker import read_structured_document
from search_preferences import CACHE
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = runpy.run_path(str(ROOT/'scripts/verify-pdf-search.py'))
INDEX, LOCATIONS, SESSION = FIXTURES['INDEX'], FIXTURES['LOCATIONS'], FIXTURES['SESSION']
ALL = INDEX['ALL']
APP = 'org.example.OpenDocumentReader'
MIME_PREFIX = 'application/vnd.oasis.opendocument.'
TYPES = {'odt': 'text', 'ods': 'spreadsheet', 'odp': 'presentation'}
ODT, ODS, ODP = 'Notes.ODT', 'Forecast.ods', 'Brief.odp'
PREFIX = 'urn:oasis:names:tc:opendocument:xmlns:'
NAMESPACES = ' '.join(f'xmlns:{prefix}="{PREFIX}{family}:1.0"' for prefix, family in (
    ('office','office'), ('text','text'), ('table','table'), ('draw','drawing'),
    ('presentation','presentation'), ('manifest','manifest')))


def package(path, body, *, kind=None, encrypted=False):
    kind = kind or TYPES[path.suffix[1:].lower()]
    mime = MIME_PREFIX+kind
    flag = '<manifest:encryption-data/>' if encrypted else ''
    with ZipFile(path, 'w', ZIP_DEFLATED) as output:
        output.writestr('mimetype', mime, compress_type=ZIP_STORED)
        output.writestr('META-INF/manifest.xml',
                        f'<manifest:manifest {NAMESPACES} manifest:version="1.3">'
                        f'<manifest:file-entry manifest:full-path="/" manifest:media-type="{mime}"/>'
                        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml">'
                        +flag+'</manifest:file-entry></manifest:manifest>')
        output.writestr('content.xml', f'<office:document-content {NAMESPACES} office:version="1.3">'
                        f'<office:body><office:{kind}>{body}</office:{kind}></office:body></office:document-content>')
        output.writestr('meta.xml', '<text>metadata should remain outside body search</text>')


def fixtures(directory):
    notes = ('<text:h>Iridescent lat<text:span>tice</text:span><text:s text:c="5"/>北海</text:h>'
             '<text:p>Report<office:annotation><text:p>annotation marker</text:p></office:annotation>'
             '<text:tab/>summary</text:p>')
    package(directory/ODT, notes)
    package(directory/'Protected.odt', notes, encrypted=True)
    package(directory/'Wrong.odt', '<text:p>Iridescent lattice</text:p>', kind='presentation')
    package(directory/'Too much XML.odt', '<text:p>'+'x'*(1024*1024)+'</text:p>')
    package(directory/ODS, '<table:table table:name="Budget"><table:table-row>'
            '<table:table-cell office:value-type="string" office:string-value="Iridescent lattice value" '
            'table:number-columns-repeated="1000"/>'
            '<table:table-cell office:value-type="float" office:value="42" table:formula="of:=formulaMarker()">'
            '<text:p>42 units</text:p></table:table-cell>'
            '</table:table-row></table:table>')
    package(directory/ODP, '<draw:page draw:name="Cover"><draw:frame><draw:text-box><text:p>Cover</text:p>'
            '</draw:text-box></draw:frame></draw:page>'
            '<draw:page draw:name="Body"><draw:frame><draw:text-box><text:p>Iridescent lattice slide</text:p>'
            '</draw:text-box></draw:frame><presentation:notes><text:p>speaker note marker</text:p>'
            '</presentation:notes></draw:page>')


def check_extractor(directory, record):
    def extract(name):
        return read_structured_document((directory/name).read_bytes(), name.rsplit('.', 1)[1].lower())

    assert extract(ODT) == ('iridescent lattice 北海 report summary', False)
    assert extract(ODS) == ('iridescent lattice value 42 units', False)
    assert extract(ODP) == ('cover iridescent lattice slide', False)
    record('the real extractor reads body paragraphs, displayed or saved cells and slide text, excluding formula source and notes')
    assert extract('Protected.odt') == ('', False) and extract('Wrong.odt') == ('', False)
    assert extract('Too much XML.odt') == ('', True)
    record('the actual parser excludes encrypted content and mismatched MIME and enforces its part size budget')


def exercise(desk, home, profile, record):
    query, view = LOCATIONS['query'], LOCATIONS['search_view']

    def shell():
        return INDEX['shell_state'](desk)

    query(desk, '?? iridescent lattice')
    assert view(desk, ALL, [ODT, ODS, ODP])['limited']
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'rendered OpenDocument delegate')
    time.sleep(.15)
    session = desk.session
    capture(session['display'], session['xauthority'], desk.run/'opendocument-search.png', session['host_window'])
    query(desk, '?? 42 units')
    view(desk, ALL, [ODS])
    record('the real Launcher mixes all three ODF types and locates formatted spreadsheet text')

    query(desk, '?? report summary')
    view(desk, ALL, [ODT])
    path = home/'Documents'/ODT
    original = path.read_bytes()
    renamed = home/'Downloads/Dispatch.odt'
    path.rename(renamed)
    view(desk, ALL, [renamed.name])
    desk.send('keydown', 'Return')
    renamed.chmod(0)
    view(desk, ALL, [])
    desk.send('keyup', 'Return')
    assert not shell()['content_open']['request']
    renamed.chmod(0o600)
    view(desk, ALL, [renamed.name])
    record('moving an ODT rebinds the result and revoking read permission withdraws its held selection')

    desk.send('key', 'Return')
    def prepared():
        content = shell()['content_open']
        index = content['selected']
        if (content['files'] == str(renamed) and index >= 0 and content['handlers'][index]['desktop_id'] == APP+'.desktop'
                and content.get('ui', {}).get('open', {}).get('enabled')):
            return content['ui']['open']
    action = wait(prepared, 'original document and registered ODT handler')
    dialog = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'] == 'Luma Search Open With' and w['visible'] and w['buffer']), None),
                  'actual OpenDocument confirmation window')
    assert not desk.window(APP)
    desk.click(dialog, action)
    opened = wait(lambda: desk.window(APP), 'mapped OpenDocument reader')
    assert opened['title'] == hashlib.sha256(original).hexdigest()
    wait(lambda: not shell()['content_open']['request'], 'confirmed ODT open completed')
    record('confirmation hands the exact original ODT to the registered test reader')

    INDEX['keep_index'](desk, profile/'config/file-search.json', True)
    query(desk, '?? iridescent lattice')
    names = [renamed.name, ODS, ODP]
    view(desk, ALL, names)
    assert INDEX['cache_names'](profile/'state'/CACHE) == set(names)
    INDEX['close_launcher'](desk, clear=False)
    LOCATIONS['click_launcher'](desk)
    state = view(desk, ALL, names)
    assert state['cache_hits'] == 3 and not state['cache_saved']
    INDEX['close_launcher'](desk)
    record('the opt-in persistent index reuses all three ODF document bodies on Launcher reopen')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'opendocument-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    for location in ('Desktop', 'Documents', 'Downloads'):
        (home/location).mkdir(parents=True, mode=0o700)
    fixtures(home/'Documents')
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-opendocument-search.py', 'scripts/verify-pdf-search.py',
               'scripts/document_search_extract.py', 'scripts/office_search_extract.py',
               'scripts/opendocument_search_extract.py', 'scripts/file_search_worker.py',
               'scripts/search_index_cache.py', 'shell/main.py', 'shell/file_search.py', 'shell/Shell.qml')
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        check_extractor(home/'Documents', record)
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            FIXTURES['install_reader'](base, profile, app_id=APP, mime_types=(MIME_PREFIX+'text',), prefix=b'PK\x03\x04')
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
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
