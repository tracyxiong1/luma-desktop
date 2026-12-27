"""A keystroke can switch Launcher from grid to list before the next Qt polish."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LauncherLayoutTest(unittest.TestCase):
    def test_rapid_filter_and_confirmation_in_one_event_turn(self):
        # Other tests may already own a QCoreApplication.
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    from types import SimpleNamespace
    from PySide6.QtCore import QObject, Slot
    from PySide6.QtGui import QGuiApplication, QInputMethodEvent
    from PySide6.QtQml import QQmlApplicationEngine
    sys.path[:0] = [str(ROOT/'shell'), str(ROOT/'scripts')]
    from launch_owners import LaunchOwners

    class Desktop(QObject):
        _root_identity = 'test'
        _directory = SimpleNamespace(entries=[dict(desktop_id='Settings.desktop', entry_fingerprint='a'*64)])
        _popups = SimpleNamespace(menu_opening=lambda popup: SimpleNamespace(identity='menu', generation=1, handle=1))

        @Slot(QObject, QObject, str, result=bool)
        def captureItem(self, popup, item, target):
            return LaunchOwners(self).capture(popup, item, target) is not None

    # Use the actual handlers from Shell.qml so this catches a regression in
    # the product. Each block ends with its matching indentation.
    shell = (ROOT/'shell/Shell.qml').read_text()
    handlers = []
    for header in ('function beginCurrent(', 'function finishCurrent(', 'function cancelKeyboard(',
                   'function cancelAttempt(', 'function allowLaunch(', 'function matchesSearchRow(',
                   'function sameFittedPress(', 'onCatalogGeometryChanged:'):
        block, = re.finditer(r'^( +)' + re.escape(header) + r'.*?^\1}$', shell, re.M | re.S)
        handlers.append(block.group())
    template = (ROOT/'tests/clients/launcher_layout.qml').read_text()
    source = template.replace('// SHELL_HANDLERS', '\n'.join(handlers))
    composition, = re.finditer(r'^( +)readonly property bool composing: preeditText.length > 0\n'
                                r'\1onComposingChanged: \{.*?^\1}$', shell, re.M | re.S)
    source = source.replace('// SEARCH_COMPOSITION', composition.group())
    app = QGuiApplication([])
    assert app.platformName() == 'offscreen'
    desktop = Desktop()
    cases = {'none': 'pressed', 'fit': 'pressed', 'query': 'cancelled', 'hidden': 'press_rejected'}
    for change in ('geometry', 'fitThenMove', 'crop', 'widen', 'midHeight'):
        cases[change] = 'layout_changed'
    for change in ('resize', 'focus', 'opening', 'target', 'row', 'ambiguous'):
        cases[change] = 'result_changed'
    cases.update(cursor='pressed', cursorDuring='pressed', preedit='idle', preeditDuring='result_changed')
    for change, expected in cases.items():
        engine = QQmlApplicationEngine()
        engine.rootContext().setContextProperty('owners', desktop)
        engine.loadData(source.encode())
        window, = engine.rootObjects()
        for _ in range(10):
            app.processEvents()
            if window.ready():
                break
        assert window.ready()
        # No event processing between the first edit, Return, and cancellation.
        window.prepare(change == 'hidden')

        def compose(text):
            field = app.focusObject()
            # A cursor attribute alone can leave Qt's composing flag set
            # after the IME has cleared the actual preedit.
            cursor = QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.Cursor, len(text), 1, None)
            app.sendEvent(field, QInputMethodEvent(text, [cursor]))
            assert field.property('text') == 'Sy' and field.property('preeditText') == text
            assert field.property('inputMethodComposing')

        if change in ('preedit', 'cursor'):
            compose('ni')
            if change == 'cursor':
                compose('')
        stage = window.press()
        assert stage == (expected if change in ('preedit', 'hidden') else 'pressed'), (change, stage)
        if change in ('cursorDuring', 'preeditDuring'):
            if change == 'preeditDuring':
                compose('ni')
            compose('')
        stage = window.release(change)
        assert stage == expected, (change, stage)
        assert window.property('finishes') == int(expected == 'pressed')
        assert window.property('cancellations') == int(expected in ('cancelled', 'layout_changed', 'result_changed'))
        window.close()


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
