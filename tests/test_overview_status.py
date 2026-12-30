"""The overview's visible actions must match its window or desktop context."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class OverviewStatusTest(unittest.TestCase):
    def test_window_and_desktop_selection(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=20, check=True)


def probe():
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'shell'))
    from panel_translations import PanelTranslator

    app = QGuiApplication([])
    translator = PanelTranslator()
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(e.toString() for e in errors))
    tokens = json.loads((root/'ui/tokens.json').read_text())
    tokens['colors'] = tokens['colors']['dark']
    engine.rootContext().setContextProperty('theme', dict(tokens=tokens, highContrast=False))
    engine.loadData(b"""
        import QtQuick
        OverviewStatus {
            id: probe
            width: 560
            height: 94
            property var samples
            bridge: QtObject {
                property var workspaces: ({entries: [{id: '1', custom_name: 'Writing'}]})
                property var workspaceSummaries: probe.samples
                function hasAnnouncementListener() { return false }
            }
            property var selected: null
            property string destination: ""
            model: ({scope: 'workspace', revision: '1', workspaces: ['1', '2'], workspace_columns: 16,
                active_workspace: '1', can_create_workspace: true, can_close_workspace: true,
                windows: selected ? 1 : 0, selection: selected, keyboard_workspace: destination})
        }
    """, QUrl.fromLocalFile(str(root/'shell/OverviewProbe.qml')))
    assert engine.rootObjects(), warnings
    window = engine.rootObjects()[0]
    assert isinstance(window, QQuickWindow)
    app.installTranslator(translator)
    engine.retranslate()

    def visible(item):
        if item.isVisible():
            yield item
            for child in item.childItems():
                yield from visible(child)

    def controls():
        QTest.qWait(60)
        return {(item.property('operation'), item.property('targetId')): item
                for item in visible(window.contentItem()) if item.property('operation')}

    try:
        buttons = controls()
        assert ('activate', '') not in buttons and ('close_window', '') not in buttons
        assert ('create_workspace', '') in buttons
        current = buttons['switch_workspace', '1']
        assert current.property('text') == '1 · Writing' and not current.isEnabled()
        assert buttons['switch_workspace', '2'].property('text') == '桌面 2'
        window.setProperty('selected', dict(window='7', name='Notes', can_close=True, position=1))
        buttons = controls()
        assert ('activate', '') in buttons and ('close_window', '7') in buttons
        window.setProperty('destination', '2')
        buttons = controls()
        assert ('activate', '') not in buttons and ('close_window', '7') not in buttons
        assert 'Shift+' in window.property('workspaceHint')
        assert buttons['switch_workspace', '2'].property('targeted')
        assert buttons['switch_workspace', '1'].property('active')
        assert window.property('keyboardWorkspaceName') == '桌面 2'
        window.setProperty('samples', {'1': dict(count=0), '2': dict(count=2, primary='Files')})
        buttons = controls()
        assert buttons['switch_workspace', '1'].property('text') == '1 · Writing'
        assert buttons['switch_workspace', '2'].property('text') == '2 · Files'
        assert buttons['switch_workspace', '2'].property('showCount')
        assert window.property('keyboardWorkspaceName') == '桌面 2 · 2 个窗口 · Files'
        window.setProperty('samples', {'2': dict(count=0)})
        buttons = controls()
        assert buttons['switch_workspace', '2'].property('text') == '2 · 空桌面'
        assert not buttons['switch_workspace', '2'].property('showCount')
        window.setProperty('samples', {})
        assert controls()['switch_workspace', '2'].property('text') == '桌面 2'
        window.setProperty('destination', '')
        window.resize(288, 118)
        buttons = controls()
        assert ('activate', '') in buttons and not window.property('workspaceHint')
        assert all(0 <= (x := item.mapToScene(item.boundingRect().topLeft()).x())
                   and x + item.width() <= window.width() for item in buttons.values())
        assert not warnings, warnings
    finally:
        window.close()


if __name__ == '__main__':
    if '--probe' in sys.argv:
        probe()
    else:
        unittest.main()
