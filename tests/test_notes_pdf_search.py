"""Search synthetic Notes PDFs through the Files worker without a desktop."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class NotesPdfSearchTests(unittest.TestCase):
    def run_probe(self, scenario):
        with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
            from preview_runtime import load_lock, location
        if not location(load_lock()).is_dir() or not (ROOT/'.local/fonts-current').is_dir():
            self.skipTest('The pinned PDF preview runtime and fonts are not prepared.')
        # Keep Qt and the font profile separate from an existing QCoreApplication.
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario],
                           env=env, timeout=30, check=True)

    def test_native_matches_highlights_and_limits(self):
        self.run_probe('matches')

    def test_scope_mixed_spellings_and_permissions(self):
        self.run_probe('scope')


def matches_probe(export, worker):
    find = worker.find_pdf
    for paper in ('A4', 'Letter'):
        data = export('中文测试，方案日期。\nMy 中文 Test 8:15\n中文测试', paper)
        original = worker.read_pdf_page_text(data, 0, None)
        assert '中⽂测试，⽅案⽇期' in original['text']
        # The literal spelling uses the original PDFium search and rectangles.
        for query, literal, count in (('中文测试', '中⽂测试', 2), ('方案日期', '⽅案⽇期', 1),
                                      ('my 中文 test', 'my 中⽂ test', 1)):
            result = find(data, query)
            assert result == find(data, literal)
            assert not result['limited'] and len(result['hits']) == count
            assert all(hit['page'] == 1 and hit['boxes'] for hit in result['hits'])
        assert worker.read_pdf_page_text(data, 0, None) == original

    # Line breaks increase the native character count for a 256-character query.
    data = export('文' * 256)
    wrapped = find(data, '文' * 256)
    assert wrapped == find(data, '⽂' * 256)
    assert len(wrapped['hits']) == 1 and len(wrapped['hits'][0]['boxes']) == worker.MAX_MATCH_RECTS
    for query in ('文' * 257, '文\0日', '  '):
        with unittest.TestCase().assertRaisesRegex(ValueError, '256'):
            find(data, query)

    data = export('中文' * 1200)
    capped = find(data, '中文')
    assert capped['limited'] and len(capped['hits']) == worker.MAX_MATCHES
    assert capped == find(data, '中⽂')
    with patch.object(worker, 'MAX_SEARCH_PAGES', 1):
        first = find(data, '中文')
        assert first['limited'] and first['hits'] == [h for h in capped['hits'] if h['page'] == 1]


def scope_probe(export, worker, notes, raw):
    find = worker.find_pdf
    data = export('中文，日期。8:15')
    with patch.object(raw, 'FPDF_GetMetaText', side_effect=AssertionError('unrelated metadata')):
        assert len(find(data, '8:15')['hits']) == 1
        assert len(find(data, '中⽂')['hits']) == 1
        assert not find(data, '中⽂，日期')['hits']

    class OtherWriter(notes.QPdfWriter):
        def setCreator(self, name):
            super().setCreator(name + ' ')

    with patch.object(notes, 'QPdfWriter', OtherWriter):
        other = export('中文')
    # Both 鼻 (CJK letter) and ⿐ (Kangxi radical) survive in this font subset.
    mixed = export('鼻 A⿐ ⻆ 〈〉 ① Ｆ')
    assert '鼻A⿐' in worker.read_pdf_page_text(mixed, 0, None)['text'].replace(' ', '')
    with patch.object(worker, 'read_pdf_text_layer', side_effect=AssertionError('unexpected text read')):
        assert not find(other, '中文')['hits'] and find(other, '中⽂')['hits']
        assert len(find(mixed, '鼻')['hits']) == 1
        with patch.object(raw, 'FPDF_GetDocPermissions', return_value=0):
            assert not find(data, '中文')['hits'] and find(data, '中⽂')['hits']
            with unittest.TestCase().assertRaisesRegex(ValueError, 'restricts copying'):
                worker.read_pdf_page_text(data, 0, None)
        with patch.object(worker, 'TEXT_CHARS', 2):
            assert not find(data, '中文')['hits']

    for query in ('A鼻', '角', '〈', '1', 'F'):
        assert not find(mixed, query)['hits']
    assert find(mixed, 'A⿐')['hits']
    with patch.object(worker, 'read_pdf_text_layer', side_effect=ValueError('missing optional text')):
        assert not find(data, '中文')['hits']


def probe(scenario):
    sys.path[:0] = [str(ROOT/'files'), str(ROOT/'shell'), str(ROOT/'scripts')]
    from PySide6.QtGui import QGuiApplication
    import note_print
    import preview_worker
    from pdf_search_extract import load_pdfium
    from typography import configure

    app = QGuiApplication([])
    _, fonts = configure(app, json.loads((ROOT/'ui/tokens.json').read_text()))
    assert app.platformName() == 'offscreen' and fonts['status'] == 'ready'
    note = note_print.NotePrint(None)

    def export(text, paper='A4'):
        assert 'pages' in note.prepare(text, paper)
        return note.pdf_bytes()

    def legacy_export(text, paper='A4'):
        # Retain real Qt subsets from before Notes repaired the text map.
        with patch.object(note_print, 'restore_cjk_text', lambda data, *_: data):
            return export(text, paper)

    if scenario == 'matches':
        current = export('中文测试，方案日期。\nMy 中文 Test 8:15\n中文测试')
        assert '中文测试，方案日期' in preview_worker.read_pdf_page_text(current, 0, None)['text']
        with patch.object(preview_worker, 'read_pdf_text_layer', side_effect=AssertionError('unneeded fallback')):
            hits = preview_worker.find_pdf(current, '中文测试')['hits']
            assert len(hits) == 2 and all(hit['boxes'] for hit in hits)
            assert not preview_worker.find_pdf(current, '中⽂测试')['hits']
        matches_probe(legacy_export, preview_worker)
    else:
        scope_probe(legacy_export, preview_worker, note_print, load_pdfium().raw)
    assert not app.allWindows()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe(sys.argv[2])
    else:
        unittest.main()
