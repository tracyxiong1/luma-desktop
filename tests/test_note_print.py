"""Exercise the note print model without a desktop, printer or on-disk PDF."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class NotePrintTests(unittest.TestCase):
    def run_probe(self, scenario):
        # The rest of the unit suite may already have a QCoreApplication.
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario],
                           env=env, timeout=30, check=True)

    def test_page_ownership_clearing_and_limits(self):
        self.run_probe('preview')

    def test_pdf_text_and_visual_pagination(self):
        with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
            from preview_runtime import load_lock, location
        if not location(load_lock()).is_dir() or not (ROOT/'.local/fonts-current').is_dir():
            self.skipTest('The pinned PDF preview runtime and fonts are not prepared.')
        self.run_probe('pdf')


def request(provider, url, width=-1):
    from PySide6.QtCore import QSize

    size = QSize()
    image = provider.requestImage(url.removeprefix('image://note-print/'), size, QSize(width, -1))
    assert image.size() == size
    return image


def preview_probe(app):
    from PySide6.QtCore import QEvent, QObject, QSize, Qt
    from PySide6.QtGui import QPdfWriter
    import note_print as model

    parent = QObject()
    note = model.NotePrint(parent)
    other = model.NotePrint(None)
    provider = note.provider()
    case = unittest.TestCase()
    assert not note.generation and not note.matches('')
    assert not note.pageImage(0) and not note.selectOutput(-1)
    text = 'draft-only-marker\n' * 110
    assert note.prepare(text, 'A4')['pages'] >= 2
    assert note.matches(text) and not note.matches(text.rstrip())
    url = note.pageImage(0)
    assert url == f'image://note-print/{note.generation}/0' and 'draft' not in url
    assert url == note.pageImage(0)
    full = request(provider, url)
    assert full.size() == QSize(1190, 1684)
    small = request(provider, url, 595)
    assert small.size() == QSize(595, 842) and small == full.scaledToWidth(595, Qt.SmoothTransformation)
    for width in (0, -1, 1190, 2000):
        assert request(provider, url, width).cacheKey() == full.cacheKey()
    original = note.generation
    assert note.selectOutput(-1) and note.generation == original
    assert note.selectOutput(0) and note.generation != original
    first = note.generation
    assert note.selectOutput(0) and note.generation == first
    assert note.selectOutput(-1) and note.generation not in (original, first)
    assert note.pageImage(0) == url and request(provider, url).cacheKey() == full.cacheKey()
    for invalid in (-2, 999, True, 0.5):
        assert not note.selectOutput(invalid) and not note.generation and not note.matches(text)
        with case.assertRaisesRegex(ValueError, 'Reopen the print preview'):
            note.pdf_bytes()
        assert note.selectOutput(-1) and note.matches(text)
    assert request(provider, url + '?stale').isNull()
    assert request(other.provider(), url).isNull()
    assert other.prepare(text, 'A4')['pages'] >= 2
    assert other.pageImage(0) != url and request(other.provider(), url).isNull()
    second = note.pageImage(1)
    assert request(provider, url, 595).isNull() and not request(provider, second).isNull()
    assert all(not note.pageImage(index) for index in (-1, 999, 0.5, True))
    assert request(provider, second).isNull()
    assert note.prepare(text, 'A4')['pages'] >= 2
    current = note.pageImage(0)
    assert current != url and request(provider, url).isNull()
    note.clear()
    assert request(provider, current).isNull()
    assert not note.matches(text) and not note.generation and not note.pageImage(0)
    assert not request(other.provider(), other.pageImage(0)).isNull()
    with case.assertRaisesRegex(ValueError, 'Reopen the print preview'):
        note.pdf_bytes()

    assert note.prepare('', 'Letter') == dict(pages=1)
    assert note.matches('') and request(provider, note.pageImage(0)).size() == QSize(1224, 1584)
    for value, paper in (('test', 'A3'), ('test', []), (None, 'A4'), ('a\0b', 'A4'),
                         ('x' * (model.MAX_LINE + 1), 'A4'),
                         ('测试\n' * 50000, 'A4'), ('a\n' * 6000, 'Letter')):
        url = note.pageImage(0)
        assert note.prepare(value, paper).get('error')
        assert request(provider, url).isNull() and not note.matches(value)
        assert not note.pageImage(0) and not note.generation
        assert note.prepare(text, 'A4')['pages'] >= 2

    class FailedWriter(QPdfWriter):
        def newPage(self):
            return False

    previous = note.pageImage(0)
    with patch.object(model.NotePrint, '_paint', side_effect=RuntimeError('render failure')):
        assert not note.pageImage(1) and request(provider, previous).isNull()
        with case.assertRaisesRegex(ValueError, 'Could not create the PDF'):
            note.pdf_bytes()
    assert not request(provider, note.pageImage(1)).isNull()
    with patch.object(model, 'QPdfWriter', FailedWriter):
        with case.assertRaisesRegex(ValueError, 'Could not create the PDF'):
            note.pdf_bytes()
    with patch.object(model, 'MAX_PDF_BYTES', 1):
        with case.assertRaisesRegex(ValueError, 'too large to print'):
            note.pdf_bytes()
    assert note.pdf_bytes().startswith(b'%PDF-') and note.matches(text)
    url = note.pageImage(0)
    parent.deleteLater()
    app.sendPostedEvents(parent, QEvent.DeferredDelete)
    assert request(provider, url).isNull()


def pdf_probe():
    from PIL import Image
    from PySide6.QtGui import QFont, QGuiApplication, QImage
    from note_print import MAX_LINE, NotePrint
    from pdf_search_extract import load_pdfium

    pdfium = load_pdfium()
    application_font = QGuiApplication.font()
    contextual = QFont.Tag.fromString('calt')
    note = NotePrint(None)
    provider = note.provider()

    def ink_bounds(image):
        return image.convert('L').point(lambda v: 255 if v < 190 else 0).getbbox()

    def exported_pages():
        pages = []
        with pdfium.PdfDocument(note.pdf_bytes()) as pdf:
            for index in range(len(pdf)):
                with closing(pdf[index]) as page, closing(page.get_textpage()) as content:
                    pages.append(content.get_text_bounded())
        return pages

    def extract(text, paper='A4', *, compare=False):
        result = note.prepare(text, paper)
        assert 'pages' in result, result
        data = note.pdf_bytes()
        assert isinstance(data, bytes) and data.startswith(b'%PDF-')
        assert str(Path.home()).encode() not in data and note.generation.encode() not in data
        rows = []
        with pdfium.PdfDocument(data) as pdf:
            assert len(pdf) == result['pages']
            metadata = pdf.get_metadata_dict()
            assert not metadata['Title'] and not metadata['Author'] and metadata['Creator'] == 'Luma Notes'
            for index in range(len(pdf)):
                with closing(pdf[index]) as page, closing(page.get_textpage()) as content:
                    assert page.get_size() == ((595, 842) if paper == 'A4' else (612, 792))
                    rows.extend(content.get_text_bounded().splitlines())
                    if not compare:
                        continue
                    image = request(provider, note.pageImage(index)).convertToFormat(QImage.Format_RGBA8888)
                    size = image.width(), image.height()
                    preview = ink_bounds(Image.frombytes('RGBA', size, bytes(image.constBits())))
                    with closing(page.render(scale=2)) as bitmap:
                        rendered = bitmap.to_pil()
                        assert size == rendered.size
                        output = ink_bounds(rendered)
                    # PDFium and Qt anti-alias strokes differently. Compare their
                    # physical extents, including the last baseline on each page.
                    assert preview and output and min(output[:2]) >= 100
                    assert output[2] <= size[0] - 100 and output[3] <= size[1] - 100
                    assert max(abs(x - y) for x, y in zip(preview, output)) <= 3
        return rows

    for paper in ('A4', 'Letter'):
        timing = 'Saturday, 8:15 am / 1:2'
        assert extract(timing, paper, compare=True) == [timing]
        with pdfium.PdfDocument(note.pdf_bytes()) as pdf, closing(pdf[0]) as page, closing(page.get_textpage()) as content:
            for phrase in ('Saturday, 8:15 am', '1:2'):
                with closing(content.search(phrase)) as finder:
                    assert finder.get_next() == (timing.index(phrase), len(phrase))
        assert QGuiApplication.font() == application_font
        assert QGuiApplication.font().isFeatureSet(contextual) == application_font.isFeatureSet(contextual)
        rows = [f'H{n:03d} 备忘录，打印预览。中文测试，方案日期。Hello, 8:15！' for n in range(110)]
        text = '\n'.join(rows)
        assert extract(text, paper, compare=True) == rows
        expected = exported_pages()
        assert len(expected) >= 3
        seen = {note.generation}
        for index in (0, 1, len(expected) - 1):
            url = note.pageImage(index)
            assert note.selectOutput(index) and note.generation not in seen
            seen.add(note.generation)
            assert exported_pages() == [expected[index]]
            assert not request(provider, url, 300).isNull()
        assert note.selectOutput(-1) and note.generation not in seen
        assert exported_pages() == expected
        assert note.selectOutput(1)
        assert note.prepare(text, paper) == dict(pages=len(expected))
        assert exported_pages() == expected and request(provider, url).isNull()
        rows = [f'Line {n:03d} Project Plan' for n in range(145)]
        assert extract('\r\n'.join(rows), paper) == rows
        assert ''.join(extract('a' * MAX_LINE, paper, compare=True)) == 'a' * MAX_LINE
        # Find the real page boundary without depending on font metrics.
        last = next(n for n in range(1, 65) if note.prepare('X\n' * n, paper)['pages'] == 2) - 1
        assert note.prepare('X\n' * last, paper) == dict(pages=1)
        assert extract('X\n' * last + 'END', paper, compare=True)[-1] == 'END'

    assert extract('') == []
    assert extract('<b>Test</b>') == ['<b>Test</b>']
    text = '备忘录，打印预览。中文测试，方案日期。〈角〉① 鼻⿐'
    assert extract(text, compare=True) == [text]
    with pdfium.PdfDocument(note.pdf_bytes()) as pdf, closing(pdf[0]) as page, closing(page.get_textpage()) as content:
        for phrase in ('备忘录', '中文测试', '方案日期'):
            with closing(content.search(phrase)) as finder:
                assert finder.get_next() == (text.index(phrase), len(phrase))

    # A supplementary character occupies two Qt positions. An unexported
    # page with an ambiguous radical must not contaminate the current page.
    result = note.prepare('⽂📎\n' + '\n' * 120 + '中文测试', 'A4')
    assert result['pages'] >= 3
    assert note.selectOutput(0)
    first, = exported_pages()
    assert first.startswith('⽂') and '文' not in first
    for index, expected in ((1, ''), (result['pages'] - 1, '中文测试')):
        assert note.selectOutput(index)
        page, = exported_pages()
        assert page.strip() == expected

    import note_print
    from note_pdf_text import restore_cjk_text

    def compare_bytes(text):
        assert 'pages' in note.prepare(text, 'A4')
        original = []

        def capture(data, document, pages):
            original.append(data)
            return restore_cjk_text(data, document, pages)

        with patch.object(note_print, 'restore_cjk_text', capture):
            fixed = note.pdf_bytes()
        raw, = original
        return raw, fixed

    # A literal radical, a shared ambiguous glyph and a compact range
    # cannot be replaced by an individual ordinary character.
    for sample in ('⽂', '⽂文', '一丨丶丿乙亅二亠人儿入八冂冖冫几'):
        raw, fixed = compare_bytes(sample)
        assert fixed == raw
    raw, fixed = compare_bytes('中文')
    assert raw != fixed and fixed == raw.replace(b'<2F42>', b'<6587>')
    for old, new in ((b'/Identity-H', b'/Identity-V'), (b'xref\n0 ', b'xref\n1 '),
                     (b'/Length ', b'/LengtH '), (b'beginbfrange', b'beginbfchar '),
                     (b'<0001> <0002> [', b'<0001> <0003> [')):
        unknown = raw.replace(old, new)
        assert unknown != raw
        assert restore_cjk_text(unknown, note._document, note._pages) == unknown


def probe(scenario):
    sys.path[:0] = [str(ROOT/'shell'), str(ROOT/'scripts')]
    from PySide6.QtGui import QGuiApplication
    from typography import configure

    app = QGuiApplication([])
    assert app.platformName() == 'offscreen'
    _, fonts = configure(app, json.loads((ROOT/'ui/tokens.json').read_text()))
    if scenario == 'pdf':
        assert fonts['status'] == 'ready'
        pdf_probe()
    else:
        preview_probe(app)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe(sys.argv[2])
    else:
        unittest.main()
