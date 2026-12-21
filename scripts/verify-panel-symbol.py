"""Check the panel symbols before Qt processes any deferred paint events."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

SOURCE = Path(__file__).resolve().parents[1]/'shell/PanelSymbol.qml'


GLYPHS = """
luma compose save save_as undo redo select_all menu_check menu_radio icon_view list_view
show_hidden sidebar refresh new_tab new_folder folder open_with info reopen cut copy duplicate
rename back up trash clipboard disclosure more zoom_in zoom_out actual_size search desktops
application_overview windows new_window activate move_window_here move_application_here
move_window_to_workspace minimize_application restore_application minimize maximize unmaximize
untile fullscreen unfullscreen center move_to_other_display disclose dismiss close controls notifications
""".split()


def check():
    view = QQuickView()
    view.setColor(QColor('black'))
    view.setInitialProperties(dict(glyph=GLYPHS[0], ink=QColor('white')))
    view.setSource(QUrl.fromLocalFile(str(SOURCE)))
    icon = view.rootObject()
    assert icon, view.errors()
    view.resize(20, 20)
    view.show()
    scale = view.devicePixelRatio()
    frames = {}
    for glyph in GLYPHS:
        icon.setProperty('glyph', glyph)
        first = view.grabWindow()
        pixels = sum(first.pixelColor(x, y).red() > 90
                     for y in range(first.height()) for x in range(first.width()))
        assert pixels >= 9 * scale**2, (glyph, scale, pixels)
        QTest.qWait(25)
        assert first == view.grabWindow(), (glyph, scale)
        frames[glyph] = first

    for a, b in (('minimize', 'close'), ('fullscreen', 'unfullscreen'), ('maximize', 'center'),
                 ('restore_application', 'minimize_application'), ('undo', 'redo'), ('save', 'save_as')):
        assert frames[a] != frames[b], (a, b)
    icon.setProperty('filledBell', True)
    filled = view.grabWindow()
    icon.setProperty('quiet', True)
    quiet = view.grabWindow()
    assert filled != quiet and frames['notifications'] not in (filled, quiet)
    icon.setProperty('glyph', 'controls')
    controls = view.grabWindow()
    assert controls.pixelColor(int(4.5 * scale), int(4.75 * scale)).red() == 0
    icon.setProperty('ink', QColor('blue'))
    selected = view.grabWindow()
    assert selected != controls
    assert all(selected.pixelColor(x, y).red() == 0
               for x in range(selected.width()) for y in range(selected.height()))
    view.close()
    print(f'{len(frames)} panel symbols and live state changes at {scale}x')


if __name__ == '__main__':
    app = QGuiApplication([])
    check()
