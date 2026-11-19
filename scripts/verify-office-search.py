#!/usr/bin/env python3
"""Exercise bounded Open XML extraction and the actual Launcher result path."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time
from zipfile import ZIP_DEFLATED, ZipFile

from capture import capture
from control_client import ControlClient
from file_search_worker import read_structured_document
from search_preferences import CACHE
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PDF = runpy.run_path(str(ROOT/'scripts/verify-pdf-search.py'))
INDEX, LOCATIONS, SESSION = PDF['INDEX'], PDF['LOCATIONS'], PDF['SESSION']
ALL = INDEX['ALL']
NS = 'http://schemas.openxmlformats.org/'
RELS = NS+'officeDocument/2006/relationships'
PKG = NS+'package/2006/'
DOCX, XLSX, PPTX = 'Notes.DOCX', 'Forecast.xlsx', 'Brief.pptx'
APP = 'org.example.OfficeSearchReader'
MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'


def relationships(*entries, relation_ns=RELS):
    rows = ''.join(f'<Relationship Id="{key}" Type="{relation_ns}/{kind}" Target="{target}" {extra}/>'
                   for key, kind, target, extra in entries)
    return f'<Relationships xmlns="{PKG}relationships">{rows}</Relationships>'


def package(path, main, content_type, entries):
    with ZipFile(path, 'w', ZIP_DEFLATED) as output:
        output.writestr('[Content_Types].xml', f'<Types xmlns="{PKG}content-types">'
                        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                        '<Default Extension="xml" ContentType="application/xml"/>'
                        f'<Override PartName="/{main}" ContentType="{content_type}"/></Types>')
        output.writestr('_rels/.rels', relationships(('rId1', 'officeDocument', main, '')))
        for name, value in entries.items():
            output.writestr(name, value)


def word(body):
    return f'<w:document xmlns:w="{NS}wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>'


def fixtures(directory):
    main = 'word/features.xml'
    body = '<w:p><w:r><w:t>Arctic BRI</w:t></w:r><w:r><w:t>DGE 北极信号</w:t></w:r></w:p>'
    word_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'
    package(directory/DOCX, main, word_type, {main:word(body)})
    package(directory/'Dtd.docx', main, word_type,
            {main:('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE document>'+word(body)).encode('utf-16')})
    package(directory/'Oversized.docx', main, word_type, {main:word(body)+' '*(1024*1024)})

    wb, ws = 'xl/book.xml', 'xl/sheets/custom sheet.xml'
    s_ns = NS+'spreadsheetml/2006/main'
    book_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml'
    package(directory/XLSX, wb, book_type, {
        wb: f'<workbook xmlns="{s_ns}" xmlns:r="{RELS}"><sheets>'
            '<sheet name="Data" sheetId="1" r:id="data"/></sheets></workbook>',
        'xl/_rels/book.xml.rels': relationships(
            ('data','worksheet','sheets/custom%20sheet.xml',''),
            ('shared','sharedStrings','/xl/content.xml',''),
            ('external','worksheet','https://example.invalid/sheet.xml','TargetMode="External"')),
        ws: f'<worksheet xmlns="{s_ns}"><sheetData><row r="1">'
            '<c r="A1" t="s"><v>0</v></c><c r="A2" t="inlineStr"><is><t>Osmium inline</t></is></c>'
            '<c r="A3"><f>formulaOnlyMarker()</f><v>42</v></c></row></sheetData></worksheet>',
        'xl/content.xml': f'<sst xmlns="{s_ns}"><si><r><t>Arctic cobalt</t></r><r><t> gauge</t></r>'
                          '</si><si><t>unreferenced marker</t></si></sst>',
    })

    pres, slide = 'ppt/presentation.xml', 'ppt/slides/relocated.xml'
    p_ns, a_ns = NS+'presentationml/2006/main', NS+'drawingml/2006/main'
    ppt_type = 'application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml'
    package(directory/PPTX, pres, ppt_type, {
        pres: f'<p:presentation xmlns:p="{p_ns}" xmlns:r="{RELS}"><p:sldIdLst>'
              '<p:sldId id="256" r:id="slide"/></p:sldIdLst></p:presentation>',
        'ppt/_rels/presentation.xml.rels': relationships(('slide','slide','slides/relocated.xml','')),
        slide: f'<p:sld xmlns:p="{p_ns}" xmlns:a="{a_ns}"><p:cSld><p:spTree><p:sp><p:txBody>'
               '<a:p><a:r><a:t>Arctic copper slide</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>',
        'ppt/slides/slide1.xml': f'<p:sld xmlns:p="{p_ns}" xmlns:a="{a_ns}">'
                                 '<a:p><a:r><a:t>orphan slide text</a:t></a:r></a:p></p:sld>',
    })
    (directory/'Broken.pptx').write_bytes(b'PK\x03\x04 broken container')


def check_extractor(directory, record):
    def extract(name):
        return read_structured_document((directory/name).read_bytes(), name.rsplit('.', 1)[1].lower())

    assert extract(DOCX) == ('arctic bridge 北极信号', False)
    assert extract(XLSX) == ('arctic cobalt gauge osmium inline 42', False)
    assert extract(PPTX) == ('arctic copper slide', False)
    record('the real extractor reads referenced Word, sheet and slide text including split formatting runs')
    assert extract('Oversized.docx') == ('', True)
    assert extract('Broken.pptx') == ('', False)
    assert extract('Dtd.docx') == ('', False)
    assert extract(DOCX) == ('arctic bridge 北极信号', False)
    record('invalid packages, a UTF-16 declaration with DTD and oversized XML are refused without losing the next extraction')


def exercise(desk, home, profile, record):
    query, view = LOCATIONS['query'], LOCATIONS['search_view']

    def shell():
        return INDEX['shell_state'](desk)

    query(desk, '?? arctic')
    assert view(desk, ALL, [DOCX, XLSX, PPTX])['limited']
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'actual Office delegate')
    time.sleep(.15)
    session = desk.session
    capture(session['display'], session['xauthority'], desk.run/'office-search.png', session['host_window'])
    query(desk, '?? osmium inline')
    view(desk, ALL, [XLSX])
    record('the actual Launcher lists all three Office formats and resolves the inline worksheet value')

    query(desk, '?? arctic bridge')
    view(desk, ALL, [DOCX])
    source = home/'Documents'/DOCX
    destination = home/'Downloads/Review.docx'
    source.rename(destination)
    view(desk, ALL, [destination.name])
    desk.send('keydown', 'Return')
    original = destination.read_bytes()
    destination.write_bytes(b'damaged Office replacement')
    view(desk, ALL, [])
    desk.send('keyup', 'Return')
    assert not shell()['content_open']['request']
    destination.write_bytes(original)
    view(desk, ALL, [destination.name])
    record('the open query tracks a moved Office document and withdraws the held selection if the replacement is damaged')

    desk.send('key', 'Return')
    def prepared():
        content = shell()['content_open']
        index = content['selected']
        if (content['files'] == str(destination) and index >= 0 and content['handlers'][index]['desktop_id'] == APP+'.desktop'
                and content.get('ui', {}).get('open', {}).get('enabled')):
            return content['ui']['open']
    action = wait(prepared, 'frozen Office document and registered handler')
    dialog = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'] == 'Luma Search Open With' and w['visible'] and w['buffer']), None),
                  'actual Office confirmation window')
    assert not desk.window(APP)
    desk.click(dialog, action)
    opened = wait(lambda: desk.window(APP), 'mapped Office test reader')
    assert opened['title'] == hashlib.sha256(original).hexdigest()
    wait(lambda: not shell()['content_open']['request'], 'Office confirmation completed')
    record('Open With passes the original document to the registered DOCX handler')

    INDEX['keep_index'](desk, profile/'config/file-search.json', True)
    query(desk, '?? arctic')
    office_names = [destination.name, XLSX, PPTX]
    view(desk, ALL, office_names)
    assert INDEX['cache_names'](profile/'state'/CACHE) == set(office_names)
    INDEX['close_launcher'](desk, clear=False)
    LOCATIONS['click_launcher'](desk)
    state = view(desk, ALL, office_names)
    assert state['cache_hits'] == 3 and not state['cache_saved']
    INDEX['close_launcher'](desk)
    record('the opt-in index reuses the verified text of DOCX, XLSX and PPTX after Launcher reopen')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'office-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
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
    sources = ('scripts/verify-office-search.py', 'scripts/verify-pdf-search.py', 'scripts/document_search_extract.py',
               'scripts/office_search_extract.py', 'scripts/file_search_worker.py', 'scripts/search_index_cache.py',
               'shell/main.py', 'shell/file_search.py', 'shell/Shell.qml')
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        check_extractor(home/'Documents', record)
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            PDF['install_reader'](base, profile, app_id=APP, mime_types=(MIME,), prefix=b'PK\x03\x04')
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
