"""Synthetic office documents for a private Linux application session."""
import os
import runpy
import subprocess
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from validation import wait
from validation_apps import ROOT, executable, foreground, launch


def presentation(path):
    mime = 'application/vnd.oasis.opendocument.presentation'
    ns = 'urn:oasis:names:tc:opendocument:xmlns:'
    styles = ''.join(f'''<style:style style:name="marker{i}" style:family="graphic">
        <style:graphic-properties draw:fill="solid" draw:fill-color="{colour}"/>
        </style:style>''' for i, colour in enumerate(('#ff0000', '#0000ff', '#00ff00'), 1))
    pages = ''.join(f'''<draw:page draw:name="Page {i}" draw:master-page-name="Default">
        <draw:frame draw:style-name="marker{i}" svg:x="2cm" svg:y="2cm" svg:width="15cm" svg:height="8cm">
        <draw:text-box><text:p>Luma Desktop · Page {i}</text:p><text:p>Welcome to the test.</text:p>
        </draw:text-box></draw:frame></draw:page>''' for i in range(1, 4))
    with ZipFile(path, 'x') as archive:
        archive.writestr('mimetype', mime)
        archive.writestr('META-INF/manifest.xml', f'''<manifest:manifest xmlns:manifest="{ns}manifest:1.0">
            <manifest:file-entry manifest:media-type="{mime}" manifest:full-path="/"/>
            <manifest:file-entry manifest:media-type="text/xml" manifest:full-path="content.xml"/>
            </manifest:manifest>''')
        archive.writestr('content.xml', f'''<office:document-content xmlns:office="{ns}office:1.0"
            xmlns:draw="{ns}drawing:1.0" xmlns:svg="{ns}svg-compatible:1.0" xmlns:text="{ns}text:1.0"
            xmlns:style="{ns}style:1.0" office:version="1.2">
            <office:automatic-styles>{styles}</office:automatic-styles>
            <office:body><office:presentation>{pages}</office:presentation>
            </office:body></office:document-content>''')


def document(home, extension):
    """Use a separate offline profile for conversion, never the GUI profile."""
    source = home.parent/'source'
    source.mkdir(exist_ok=True)
    path = home/({'odt': 'edit', 'docx': 'edit', 'ods': 'table', 'xlsx': 'table',
                  'odp': 'deck', 'pptx': 'deck'}[extension] + '.' + extension)
    options = []
    if extension in ('odt', 'docx'):
        original = source/'edit.txt'
        original.write_text('Luma 2026\n')
    elif extension in ('ods', 'xlsx'):
        original = source/'table.csv'
        original.write_text('Amount,Product\n5,Pencils\n4,Pens\n')
        options.append('--infilter=Text - txt - csv (StarCalc):44,34,76,1')
    else:
        if extension == 'odp':
            presentation(path)
            return path
        original = source/'deck.odp'
        presentation(original)
    subprocess.run([executable('libreoffice'), '-env:UserInstallation=' + (source/'profile').as_uri(),
                    '--headless', '--norestore', *options, '--convert-to', extension,
                    '--outdir', home, original], check=True, capture_output=True, timeout=45,
                   env=dict(os.environ, HOME=str(source), SAL_USE_VCLPLUGIN='svp'))
    assert path.is_file()
    return path


def saved_xml(path, member):
    # A save may be between archive creation and the final directory write.
    try:
        with ZipFile(path) as archive:
            root = ET.fromstring(archive.read(member))
            return root if archive.testzip() is None else None
    except (FileNotFoundError, BadZipFile, KeyError, ET.ParseError):
        return None


def contains(path, member, text):
    root = saved_xml(path, member)
    return root is not None and text in ''.join(root.itertext())


def writer_saved(path, expected):
    root = saved_xml(path, 'content.xml')
    body = root.find('{*}body/{*}text') if root is not None else None
    if body is None:
        return False
    # The one-line fixture must be replaced in full. A search across the
    # whole archive also matches metadata and edits made before selection.
    paragraphs = body.findall('.//{*}p')
    return (len(paragraphs) == 1 and ''.join(paragraphs[0].itertext()) == expected
            and ''.join(body.itertext()) == expected
            and all(child.tag.endswith('}span') for child in paragraphs[0].iter() if child is not paragraphs[0]))


def libreoffice(home, desk, page):
    """Open real ODF entries from Files and preserve the user's MIME choice."""
    open_file = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))['launch_from_files']
    paths = [document(home, kind) for kind in ('odt', 'ods', 'odp')]
    preference = desk.run/'config/mimeapps.list'
    expected = b'[Default Applications]\napplication/vnd.oasis.opendocument.text=libreoffice-writer.desktop;\n'
    with preference.open('xb') as file:
        file.write(expected)
    desk.request_app('org.luma.Files.desktop')
    files = wait(lambda: desk.window('org.luma.Files'), 'Files')
    for doc, app in zip(paths, ('Writer', 'Calc', 'Impress'), strict=True):
        original = doc.read_bytes()
        open_file(desk, files, doc)

        def ready():
            window = foreground(desk)
            if not window:
                return
            if window['id'] == editor['id']:
                return window
            if window['parent'] == editor['id'] and window['pid'] == editor['pid'] and any(
                    name in window['title'] for name in ('Tip of the Day', 'Select a Template')):
                desk.send('key', 'Escape')
                wait(lambda: not foreground(desk, lambda w: w['id'] == window['id']), 'tip closed', 5)

        editor = wait(lambda: next((w for w in desk.state()['windows'] if doc.name in w['title']
                                    and app in w['title'] and w['buffer']), None), 'document mapped', 30)
        # The first-run Tip of the Day can appear after the document.
        page.wait_for_timeout(1500)
        window = wait(ready, app + ' owns the active document')
        assert window['backend'] == 'wayland'
        if app == 'Writer':
            # Writer dispatches Select All on an idle turn. Its Wayland
            # primary selection is the receipt for this document.
            before = desk.control.request('metrics')['primary_generation']
            desk.send('key', 'ctrl+a')
            wait(lambda: desk.control.request('metrics')['primary_generation'] > before,
                 'Writer selected the original paragraph')
            assert foreground(desk, lambda w: w['id'] == editor['id'])
            desk.send('type', '--clearmodifiers', 'writer42', 'key', 'ctrl+s')
            wait(lambda: writer_saved(doc, 'writer42'), 'Writer replaced the whole paragraph')
        desk.send('key', 'ctrl+q')
        wait(lambda: not any(w['id'] == window['id'] for w in desk.state()['windows']), app + ' closed')
        if app != 'Writer':
            assert doc.read_bytes() == original
        assert preference.read_bytes() == expected


def wps_editor(desk, page, path):
    """First-run decisions belong to the operator of the disposable UI."""
    def editor_or_prompt():
        return foreground(desk, lambda w: w['app_id'] == 'wpsoffice' and
                          (path.name in w['title'] or w['modal_hint'] or 'License Agreement' in w['title']))

    window = wait(editor_or_prompt, 'WPS document or first-run prompt', 45)
    if path.name not in window['title']:
        if os.getenv('PWDEBUG') != '1':
            raise RuntimeError('WPS requires manual setup in the isolated session. Use PWDEBUG=1.')
        print('Handle first-run prompts in the private desktop, then resume in Playwright.', flush=True)
        page.pause()
    window = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'wpsoffice'
                                     and path.name in w['title'] and not w['modal_hint']), 'active WPS document')
    assert window['backend'] == 'x11' and window['x11_owner']
    return window


def check_sheet(path, expected):
    # Checking sharedStrings alone could accept an unused or misplaced edit.
    with ZipFile(path) as archive:
        strings = ET.fromstring(archive.read('xl/sharedStrings.xml')).findall('{*}si')
        root = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        cell = root.find(".//{*}c[@r='A4']")
        assert cell is not None and cell.findtext('{*}f') == 'A2+A3' and float(cell.findtext('{*}v')) == 9
        edit = root.find(".//{*}c[@r='B4']")
        assert edit is not None and edit.get('t') == 's'
        index = int(edit.findtext('{*}v'))
        assert 0 <= index < len(strings) and ''.join(strings[index].itertext()) == expected


def wps(home, desk, page, *, kind, compose, colour, keyboard_only=False):
    app, member = {'docx': ('wps', 'word/document.xml'), 'xlsx': ('et', 'xl/sharedStrings.xml'),
                   'pptx': ('wpp', 'ppt/slides/slide2.xml')}[kind]
    folder = home/'Documents'
    folder.mkdir(exist_ok=True)
    path = document(folder, kind)
    launch(desk, [executable(app), path])
    window = wps_editor(desk, page, path)

    def keys(*names):
        for name in names:
            desk.send('key', name)
            page.wait_for_timeout(120)

    # Each format embeds an editor inside its X11 host. Apply the requested
    # focus gesture before any format-specific keyboard navigation.
    if not keyboard_only:
        scale = desk.state()['outputs'][0]['scale']
        x = window['x'] + window['width']//2
        y = window['y'] + window['height']*3//4
        desk.send('mousemove', x*scale, y*scale, 'click', 1)
        assert foreground(desk, lambda w: w['id'] == window['id'])

    if kind == 'docx':
        keys('ctrl+End', 'Return')
    elif kind == 'xlsx':
        keys('ctrl+Home', 'Down', 'Down', 'Down', 'Equal', 'a', '2', 'shift+Equal', 'a', '3', 'Return')
        keys('ctrl+Home', 'Down', 'Down', 'Down', 'Right')
    else:
        keys('PageDown', 'Tab', 'F2', 'End', 'space')
    desk.send('type', '--clearmodifiers', 't42')
    page.wait_for_timeout(350)
    compose(desk, page)
    if kind == 'xlsx':
        keys('Return')
    keys('ctrl+s')
    wait(lambda: contains(path, member, 't42你好x'), 'WPS saved the mixed-language edit', 12)
    if kind == 'xlsx':
        check_sheet(path, 't42你好x')
    if kind == 'pptx':
        keys('Escape', 'Escape', 'F5')
        show = wait(lambda: foreground(desk, lambda w: 'Slide Show' in w['title'] and path.name in w['title']),
                    'WPS slideshow')
        assert show['id'] != window['id'] and show['backend'] == 'x11'
        def slide(marker):
            current = foreground(desk, lambda w: w['id'] == show['id'])
            return current and current['fullscreen'] and colour(page) == marker

        wait(lambda: slide('red'), 'the slideshow presents the first slide fullscreen')
        keys('PageDown')
        wait(lambda: slide('blue'), 'the slideshow advanced to the edited slide')
        keys('Escape')
        wait(lambda: foreground(desk, lambda w: w['id'] == window['id']), 'original WPS editor after slideshow')
