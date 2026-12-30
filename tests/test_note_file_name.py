"""Edit a Notes filename through the real save panel on the offscreen platform."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class NoteFileNameTests(unittest.TestCase):
    def run_probe(self, scenario):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario],
                           env=env, timeout=20, check=True)

    def test_save_as_deletes_one_character(self):
        self.run_probe('txt')

    def test_pdf_deletes_one_character(self):
        self.run_probe('pdf')

    def test_stem_selection_and_explicit_names(self):
        self.run_probe('selection')

    def test_pasting_the_suggested_extension_for_other_text_files(self):
        self.run_probe('extensions')

    def test_type_an_explicit_full_name(self):
        self.run_probe('full')

    def test_typing_corrections_and_input_method(self):
        self.run_probe('typing')

    def test_undo_restores_a_name_with_repeated_suffixes(self):
        self.run_probe('undo')


def probe(scenario):
    shell = Path(__file__).resolve().parents[1]/'shell'
    sys.path.insert(0, str(shell))
    from main import Appearance, OutputObserver, Probe
    from notes_windows import NotesWindows
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QInputMethodEvent
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=800, height=600))])
    windows = NotesWindows(None, Appearance(app), outputs, shell/'Probe.qml', Probe)
    meta = Qt.MetaModifier
    key = QTest.keyClick
    home = Path.home()
    names = {'txt': 'work.txt2.txt', 'pdf': 'work.pdf2.txt', 'undo': 'work.pdf.txt'}
    source = home/names.get(scenario, 'Quarterly report.txt')
    source.write_text('Synthetic note')

    def open_panel(pdf=True):
        window.requestActivate()
        assert QTest.qWaitForWindowActive(window)
        if pdf:
            key(window, Qt.Key_P, meta)
            parent, = [w for w in app.allWindows() if w.isVisible() and w.objectName() == 'notePrint']
            assert QTest.qWaitForWindowActive(parent)
            key(parent, Qt.Key_Return)
        else:
            parent = window
            key(window, Qt.Key_S, meta | Qt.ShiftModifier)
        panel, = [w for w in app.allWindows() if w.isVisible() and w.transientParent() == parent]
        assert QTest.qWaitForWindowActive(panel)
        field = panel.findChild(QQuickItem, 'noteSaveName')
        assert field.hasActiveFocus() and field.property('selectedText') == source.stem
        return panel, field

    def paste(value):
        app.clipboard().setText(value)
        key(panel, Qt.Key_V, meta)

    def commit(text):
        event = QInputMethodEvent()
        event.setCommitString(text)
        app.sendEvent(field, event)

    def check(value, target=None):
        assert field.property('text') == value, (field.property('text'), value)
        assert panel.property('target') == str(home/(target or value)), panel.property('target')

    def cancel():
        parent = panel.transientParent()
        key(panel, Qt.Key_Escape)
        if parent != window:
            assert QTest.qWaitForWindowActive(parent)
            key(parent, Qt.Key_Escape)
        assert QTest.qWaitForWindowActive(window)

    try:
        assert windows.start(False)
        engine, _, note = windows.opened[1]
        window = engine.rootObjects()[0]
        note.openNote(QUrl.fromLocalFile(str(source)))
        QTest.qWait(50)
        if scenario == 'extensions':
            for suffix in ('.md', '.text', '.csv', '.MD', '.笔记'):
                source = home/('Book' + suffix)
                source.write_text('Synthetic note')
                note.openNote(QUrl.fromLocalFile(str(source)))
                panel, field = open_panel(False)
                paste('Plan' + suffix.lower())
                check('Plan' + suffix.lower())
                key(panel, Qt.Key_A, meta)
                paste('Keep' + suffix + suffix)
                check('Keep' + suffix + suffix)
                cancel()
                assert source.read_text() == 'Synthetic note'
            return
        panel, field = open_panel(scenario != 'txt')
        if scenario in ('txt', 'pdf'):
            suffix = '.' + scenario
            key(panel, Qt.Key_End)
            for _ in suffix:
                key(panel, Qt.Key_Left)
            key(panel, Qt.Key_Backspace)
            expected = 'work' + suffix + suffix
            check(expected)
            key(panel, Qt.Key_Return)
            assert QTest.qWaitForWindowActive(window)
            data = (home/expected).read_bytes()
            if scenario == 'pdf':
                assert data.startswith(b'%PDF-')
            else:
                assert data == source.read_bytes()
            assert not (home/('work' + suffix)).exists()
        elif scenario == 'undo':
            check('work.pdf.pdf')
            key(panel, Qt.Key_A)
            check('a.pdf')
            key(panel, Qt.Key_Z, meta)
            check('work.pdf.pdf')
            assert field.property('selectedText') == 'work.pdf'
            key(panel, Qt.Key_Z, meta | Qt.ShiftModifier)
            check('a.pdf')
            cancel()
        elif scenario == 'full':
            key(panel, Qt.Key_A, meta)
            commit('F')
            for char in 'ull.pdf.pdf':
                key(panel, Qt.Key_Period if char == '.' else getattr(Qt, 'Key_' + char.upper()))
            check('Full.pdf.pdf')
            key(panel, Qt.Key_Return)
            assert QTest.qWaitForWindowActive(window)
            assert (home/'Full.pdf.pdf').read_bytes().startswith(b'%PDF-')
            assert not (home/'Full.pdf').exists()
        elif scenario == 'selection':
            paste('Report.pdf')
            check('Report.pdf')
            key(panel, Qt.Key_A, meta)
            paste('Full.pdf.pdf')
            check('Full.pdf.pdf')
            key(panel, Qt.Key_A, meta)
            paste('Report')
            check('Report', 'Report.pdf')
            cancel()
            panel, field = open_panel(False)
            paste('Short.TXT')
            check('Short.TXT')
            key(panel, Qt.Key_A, meta)
            paste('Full.txt.txt')
            check('Full.txt.txt')
            cancel()
        else:
            for k in (Qt.Key_R, Qt.Key_Period, Qt.Key_P, Qt.Key_D, Qt.Key_D, Qt.Key_Backspace, Qt.Key_F):
                key(panel, k)
            check('r.pdf')
            cancel()
            panel, field = open_panel()
            paste('repot.pd')
            key(panel, Qt.Key_Home)
            for _ in range(4):
                key(panel, Qt.Key_Right)
            key(panel, Qt.Key_R)
            check('report.pd.pdf')
            key(panel, Qt.Key_End)
            for _ in '.pdf':
                key(panel, Qt.Key_Left)
            key(panel, Qt.Key_F)
            check('report.pdf')
            cancel()
            panel, field = open_panel()
            paste('r.pdx')
            key(panel, Qt.Key_Left, Qt.ShiftModifier)
            key(panel, Qt.Key_F)
            check('r.pdf')
            cancel()
            panel, field = open_panel()
            paste('r.pdf')
            check('r.pdf')
            key(panel, Qt.Key_Z, meta)
            check('Quarterly report.pdf')
            assert field.property('selectedText') == source.stem
            paste('s.pdf')
            check('s.pdf')
            cancel()
            panel, field = open_panel()
            app.sendEvent(field, QInputMethodEvent('ceshi', []))
            assert field.property('inputMethodComposing')
            commit('测试.pdf')
            check('测试.pdf')
            cancel()
            panel, field = open_panel()
            commit('短.PDF')
            check('短.PDF')
            cancel()
            panel, field = open_panel()
            paste('draft.pdf2')
            key(panel, Qt.Key_Backspace)
            check('draft.pdf.pdf')
            key(panel, Qt.Key_Z, meta)
            check('draft.pdf2.pdf')
            key(panel, Qt.Key_Left)
            key(panel, Qt.Key_Delete)
            check('draft.pdf.pdf')
            cancel()
            for sample, left in [('r.pdf2', 0), ('r.pxdf', 2)]:
                panel, field = open_panel()
                paste(sample)
                for _ in range(left):
                    key(panel, Qt.Key_Left)
                key(panel, Qt.Key_Backspace)
                check('r.pdf.pdf')
                key(panel, Qt.Key_End)
                for _ in '.pdf':
                    key(panel, Qt.Key_Left)
                key(panel, Qt.Key_Backspace)
                check('r.pd.pdf')
                key(panel, Qt.Key_Z, meta)
                check('r.pdf.pdf')
                assert field.property('canRedo')
                key(panel, Qt.Key_Z, meta | Qt.ShiftModifier)
                check('r.pd.pdf')
                cancel()
        assert source.read_text() == 'Synthetic note'
        if scenario not in ('txt', 'pdf', 'full'):
            assert note.path == source and not note.dirty and not list(home.glob('*.pdf'))
    finally:
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe(sys.argv[2])
    else:
        unittest.main()
