"""Files pointer gestures and the commands they leave available in the focused view."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class FilesPointerSelectionTest(unittest.TestCase):
    def run_probe(self, scenario):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, XDG_DATA_HOME=home+'/data',
                       XDG_STATE_HOME=home+'/state', XDG_CONFIG_HOME=home+'/config',
                       QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
                       QT_QUICK_CONTROLS_STYLE='Fusion', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario], env=env, timeout=35, check=True)

    def test_command_click_copy_and_clear_across_views(self):
        self.run_probe('views')

    def test_grid_marquee_previews_and_commits_the_same_toggles(self):
        self.run_probe('grid')

    def test_background_press_cancellation_and_context_menu(self):
        self.run_probe('context')

    def test_commands_follow_selection_without_moving_the_cursor(self):
        self.run_probe('target')

    def test_held_background_click_stops_on_view_or_focus_change(self):
        self.run_probe('held')


def probe(scenario):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'files'))
    from main import Appearance, FilesWindows, OutputObserver
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtQml import QQmlEngine, QQmlExpression
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QSignalSpy, QTest
    from PySide6.QtWidgets import QApplication

    def wait(predicate):
        deadline = time.monotonic() + 6
        while not predicate():
            assert time.monotonic() < deadline
            QTest.qWait(20)

    def frame():
        signal = QSignalSpy(window.frameSwapped)
        window.update()
        assert signal.wait(2000)

    def row(index):
        expression = QQmlExpression(context, listing, f'itemAtIndex({index})')
        item, undefined = expression.evaluate()
        assert not undefined and isinstance(item, QQuickItem)
        return item

    def point(item, x=None, y=None):
        return item.mapToScene(QPointF(item.width()/2 if x is None else x,
                                       item.height()/2 if y is None else y)).toPoint()

    def click(index, modifiers=Qt.NoModifier):
        QTest.mouseClick(window, Qt.LeftButton, modifiers, point(row(index)))

    def view(mode):
        windows.setViewMode(mode)
        wait(lambda: window.property('listShortcutEnabled') and listing.property('viewMode') == mode)
        frame()
        frame()

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=1320, height=850))])
    windows = FilesWindows(Appearance(app, multiple_engines=True), outputs, None)
    folder = Path.home()/'Work'
    folder.mkdir()
    names = ['Budget.txt', 'Client.txt', 'Draft.txt', 'Invoice.txt']
    for name in names:
        (folder/name).write_text('sample')
    if scenario in ('context', 'target'):
        (folder/'Folder').mkdir()
    count = len(list(folder.iterdir()))
    try:
        assert windows.open(str(folder), 1)
        browser, _ = windows.opened[1]
        window = browser.window
        context = QQmlEngine.contextForObject(window)
        listing = context.objectForName('listing')
        assert QTest.qWaitForWindowActive(window)
        window.resize(1120, 670)
        wait(lambda: window.property('listShortcutEnabled') and browser.rowCount() == count)
        ctrl, meta, shift = Qt.ControlModifier, Qt.MetaModifier, Qt.ShiftModifier

        if scenario == 'views':
            for mode in ('list', 'icons', 'columns', 'gallery'):
                view(mode)
                click(0)
                click(2, meta)
                assert browser.selectedRows == [0, 2], (mode, browser.selectedRows)
                app.clipboard().clear()
                QTest.keyClick(window, Qt.Key_C, meta)
                urls = app.clipboard().mimeData().urls()
                assert [Path(url.toLocalFile()) for url in urls] == [folder/names[i] for i in (0, 2)]
                click(3, meta | shift)
                assert browser.selectedRows == [0, 2, 3]
                click(2, meta)
                assert browser.selectedRows == [0, 3]
                click(3, ctrl)
                assert browser.selectedRows == [0]
                click(0)
                click(2, shift)
                assert browser.selectedRows == [0, 1, 2]
                blank = (point(listing, x=listing.width()-18) if mode == 'gallery'
                         else point(listing, y=listing.height()-22))
                QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, blank)
                assert browser.selectedRows == [] and browser.selectedRow == 2 and listing.hasActiveFocus()
                for key in (Qt.Key_Return, Qt.Key_F2):
                    QTest.keyClick(window, key)
                    frame()
                    assert window.property('listShortcutEnabled') and not browser.selectedRows
                forward = Qt.Key_Right if mode in ('icons', 'gallery') else Qt.Key_Down
                QTest.keyClick(window, forward, shift)
                assert browser.selectedRows == [2, 3]
                QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, blank)
                QTest.keyClick(window, Qt.Key_Left if forward == Qt.Key_Right else Qt.Key_Up)
                assert browser.selectedRows == [2]
            return

        if scenario == 'grid':
            view('icons')
            marquee = context.objectForName('marquee')
            click(0)
            click(1, ctrl)
            start = point(row(1), 3, row(1).height()+4)
            end = point(row(2), row(2).width()-3, 5)
            for modifier, expected in ((meta, [0, 2]), (ctrl, [0, 1]), (shift, [0, 1, 2])):
                previous = browser.selectedRows
                QTest.mousePress(window, Qt.LeftButton, modifier, start)
                QTest.mouseMove(window, end)
                wait(lambda: marquee.property('selecting'))
                assert browser.selectedRows == previous
                assert [i for i in range(4) if row(i).property('highlighted')] == expected
                QTest.mouseRelease(window, Qt.LeftButton, modifier, end)
                assert browser.selectedRows == expected
            QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
            QTest.mouseMove(window, end)
            wait(lambda: marquee.property('selecting'))
            QTest.keyClick(window, Qt.Key_Escape)
            QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, end)
            assert browser.selectedRows == [0, 1, 2]
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, start)
            assert not browser.selectedRows
            return

        view('list')
        menu = context.objectForName('fileMenu')
        blank = point(listing, y=listing.height()-22)
        if scenario == 'target':
            from itertools import count as serials

            # Stop at the Shell boundary, verifying the request sent on key release.
            receipts, requests = serials(), []
            app.input_receipt = lambda: str(next(receipts))
            browser.opener.connect_request = requests.append
            click(0)
            click(1, meta)
            click(0, meta)
            assert browser.selectedRows == [1] and browser.selectedRow == 0
            QTest.keyClick(window, Qt.Key_O, meta)
            assert Path(browser.path) == folder
            assert [[s['uri'] for s in r['sources']] for r in requests] == [[(folder/names[0]).as_uri()]]
            QTest.keyClick(window, Qt.Key_F10, shift)
            wait(lambda: menu.property('opened'))
            assert menu.property('row') == 1 and browser.selectedRows == [1]
            QTest.keyClick(window, Qt.Key_Escape)
            wait(lambda: window.property('listShortcutEnabled'))
            QTest.keyClick(window, Qt.Key_Return)
            wait(lambda: window.property('collaborationFocus') == 'destination')
            assert context.objectForName('destination').property('text') == names[0]
            QTest.keyClick(window, Qt.Key_Escape)
            wait(lambda: window.property('listShortcutEnabled'))
            QTest.keyPress(window, Qt.Key_O, meta)
            browser.select(0)
            QTest.keyRelease(window, Qt.Key_O, meta)
            assert Path(browser.path) == folder and len(requests) == 1
            QTest.keyClick(window, Qt.Key_J, ctrl)
            assert browser.selectedRows == [0] and browser.selectedRow == 1
            QTest.keyClick(window, Qt.Key_Down, ctrl)
            wait(lambda: Path(browser.path) == folder/'Folder')
            assert len(requests) == 1
            return

        if scenario == 'held':
            click(0)
            click(2, shift)
            QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, blank)
            QTest.keyClick(window, Qt.Key_3, meta)
            wait(lambda: listing.property('viewMode') == 'columns')
            frame()
            QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, blank)
            assert browser.selectedRows == [0, 1, 2]
            view('list')
            QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, blank)
            QTest.keyClick(window, Qt.Key_L, ctrl)
            wait(lambda: window.property('collaborationFocus') == 'address')
            QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, blank)
            assert window.property('collaborationFocus') == 'address' and browser.selectedRows == [0, 1, 2]
            QTest.keyClick(window, Qt.Key_Escape)
            wait(lambda: window.property('listShortcutEnabled'))
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, blank)
            assert not browser.selectedRows
            return

        click(0)
        click(2, meta)
        QTest.mouseClick(window, Qt.RightButton, Qt.NoModifier, point(row(2)))
        wait(lambda: menu.property('opened'))
        assert browser.selectedRows == [0, 2] and not menu.property('backgroundMenu')
        QTest.keyClick(window, Qt.Key_Escape)
        wait(lambda: window.property('listShortcutEnabled'))
        QTest.mouseClick(window, Qt.LeftButton, ctrl, blank)
        assert browser.selectedRows == [0, 2]
        QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, blank)
        browser.select(1)
        QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, blank)
        assert browser.selectedRows == [1]
        QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, blank)
        generation = browser.generation
        browser.refresh()
        wait(lambda: not browser.busy and generation != browser.generation)
        QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, blank)
        assert browser.selectedRows == [1]
        click(0)
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, blank)
        assert browser.selectedRows == [] and browser.selectedRow == 0
        for key, modifier in ((Qt.Key_O, meta), (Qt.Key_Down, ctrl)):
            QTest.keyClick(window, key, modifier)
            assert Path(browser.path) == folder and not browser.selectedRows
        QTest.keyClick(window, Qt.Key_F10, shift)
        wait(lambda: menu.property('opened'))
        assert menu.property('backgroundMenu') and not browser.selectedRows
        QTest.keyClick(window, Qt.Key_Escape)
        wait(lambda: window.property('listShortcutEnabled'))
        QTest.keyClick(window, Qt.Key_Down)
        assert browser.selectedRows == [1]
    finally:
        app.clipboard().clear()
        windows.quit()
        wait(lambda: not windows.opened)
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe(sys.argv[2])
    else:
        unittest.main()
