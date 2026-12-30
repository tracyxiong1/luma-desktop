#!/usr/bin/env python3
"""Exercise Files shortcuts in the real chooser window with software rendering."""
import os
from pathlib import Path
import sys
import tempfile
import time

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'files'))
from chooser import Appearance, Chooser, OutputObserver, QGuiApplication, load_chooser_window, shiboken6
from menu_translations import FilesTranslator


def wait(condition, description):
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(description)
        QTest.qWait(15)


def exercise(app, home, mode, appearance):
    folder = home / mode
    child = folder / 'sub'
    child.mkdir(parents=True)
    (child / '.hidden').touch()
    # The caller can supply the same words as the defaults, with its own mnemonic.
    labels = dict(title='Open file', accept_label='_Open') if mode == 'open' else {}
    chooser = Chooser(dict(mode=mode, current_folder=str(folder), current_name='Draft.txt', **labels))
    browser = chooser.browser
    outputs = OutputObserver(app)
    engine, window = load_chooser_window(chooser, appearance, outputs)
    ctrl, shifted = Qt.ControlModifier, Qt.ControlModifier | Qt.ShiftModifier

    def key(code, modifiers=ctrl):
        QTest.keyClick(window, code, modifiers)
        QTest.qWait(20)

    def loaded(directory):
        wait(lambda: not browser.busy and browser.path == str(directory), str(directory))

    try:
        window.show()
        window.requestActivate()
        wait(window.isActive, 'active chooser')
        loaded(folder)
        assert appearance.chooseLanguage('zh-CN')
        wait(lambda: window.title().endswith(' — 文件选择器'), 'translate the open chooser')
        if mode == 'open':
            assert chooser.title == 'Open file' and chooser.acceptLabel == 'Open' and chooser.acceptShortcut
        else:
            assert chooser.title == '保存文件' and chooser.acceptLabel == '保存' and chooser.fileName == 'Draft.txt'
        assert appearance.chooseLanguage('en')
        wait(lambda: window.title().endswith(' — File Chooser'), 'return to English')
        assert browser.path == str(folder) and chooser.result is None
        key(Qt.Key_H, shifted)
        loaded(home)
        key(Qt.Key_O, shifted)
        loaded(home / 'Documents')
        key(Qt.Key_L, ctrl | Qt.AltModifier)
        loaded(home / 'Downloads')
        for previous in (home / 'Documents', home, folder):
            key(Qt.Key_BracketLeft)
            loaded(previous)
        if mode == 'save':
            # A retry against the absent compositor would clear the synthetic compact work area.
            outputs.retry.stop()
            outputs.update_areas([dict(name='small', work_area=dict(x=0, y=0, width=320, height=240))])
            wait(lambda: window.width() == 320 and window.height() == 240, 'compact chooser')
            key(Qt.Key_F)
            wait(lambda: chooser.ui['nameFilterInput']['focused'], 'compact name filter')
            key(Qt.Key_S, Qt.NoModifier)
            wait(lambda: browser.nameFilter == 's', 'filter query')
        key(Qt.Key_G, shifted)
        wait(lambda: chooser.ui.get('addressFocused'), 'Go to Folder selects the address')
        assert not browser.nameFilter
        for code in (Qt.Key_S, Qt.Key_U, Qt.Key_B, Qt.Key_Return):
            key(code, Qt.NoModifier)
        loaded(child)
        key(Qt.Key_BracketLeft)
        loaded(folder)
        key(Qt.Key_BracketRight)
        loaded(child)
        key(Qt.Key_Period, shifted)
        wait(lambda: browser.showHidden and not browser.busy and browser.rowCount() == 1, 'hidden file')
        key(Qt.Key_H)
        wait(lambda: not browser.showHidden and not browser.busy and browser.rowCount() == 0, 'hide again')
        for count, (code, modifiers) in enumerate(((Qt.Key_R, ctrl), (Qt.Key_F5, Qt.NoModifier)), 1):
            (child / str(count)).touch()
            key(code, modifiers)
            wait(lambda: not browser.busy and browser.rowCount() == count, 'refreshed files')
        if mode == 'save':
            key(Qt.Key_N, shifted)
            wait(lambda: chooser.creatingFolder, 'new folder dialog')
            generation = browser.generation
            key(Qt.Key_H, shifted)
            key(Qt.Key_BracketLeft)
            key(Qt.Key_Period, shifted)
            key(Qt.Key_R)
            key(Qt.Key_G, shifted)
            assert chooser.creatingFolder and not browser.showHidden and browser.generation == generation
            key(Qt.Key_Escape, Qt.NoModifier)
            wait(lambda: not chooser.creatingFolder, 'folder dialog dismissed')
            assert chooser.fileName == 'Draft.txt'
        assert chooser.result is None
        print(mode, 'navigation, visibility, refresh and request state passed')
    finally:
        chooser.cancel()
        wait(lambda: browser.closingReady, 'chooser shutdown')
        shiboken6.delete(engine)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(HOME=directory, XDG_RUNTIME_DIR=directory, XDG_CONFIG_HOME=directory,
                          LUMA_CHOOSER_STATE_LOG=str(Path(directory) / 'state.json'),
                          QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
        for name in ('Downloads', 'Documents'):
            (Path(directory) / name).mkdir()
        app = QGuiApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
        appearance = Appearance(app, translator=FilesTranslator)
        for mode in ('open', 'save'):
            exercise(app, Path(directory), mode, appearance)
