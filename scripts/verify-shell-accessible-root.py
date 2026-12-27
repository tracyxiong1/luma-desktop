#!/usr/bin/env python3
"""Compare the Shell application root with stock Qt in private, offscreen processes."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]


def verify_case(mode, library):
    sys.path[:0] = [str(ROOT/'scripts'), str(ROOT/'shell')]
    import qt_runtime
    selected = qt_runtime.preload_python_gui() if mode == 'bridge' else None
    from desktop_package import activate
    activate()
    from luma.shell.input_receipts import ReceiptApplication
    from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, Qt, QUrl
    from PySide6.QtGui import QAccessible, QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickWindow
    import shiboken6

    app = (QGuiApplication if mode == 'foreign' else ReceiptApplication)([])
    assert app.platformName() == 'offscreen'
    pointer = shiboken6.getCppPointer(app)[0]
    if mode == 'bridge':
        # No platform Wayland plugin in offscreen mode. Use the same explicit
        # client loading as the independent notification regression.
        lib = Path(selected['library']).parent
        client = ctypes.CDLL(str(lib/'libQt6WaylandClient.so.6'), mode=os.RTLD_GLOBAL | os.RTLD_NOW)
        expected = os.environ[qt_runtime.GUI_NOTIFY_SHA256_ENV]
        os.environ[qt_runtime.GUI_NOTIFY_SHA256_ENV] = '0' * 64
        try:
            qt_runtime.load_gui_notify()
        except RuntimeError as error:
            assert 'changed' in str(error)
        else:
            raise AssertionError('A mismatched Luma helper digest was accepted')
        finally:
            os.environ[qt_runtime.GUI_NOTIFY_SHA256_ENV] = expected
        app.install_input_receipts(shell_root=True)
        assert not app.input_receipts_failed()
        assert client and lib/qt_runtime.GUI_NOTIFY_FILE == library
    elif mode != 'stock':
        helper = ctypes.CDLL(str(library), mode=ctypes.RTLD_LOCAL | os.RTLD_NOW)
        register = helper.luma_shell_accessible_root_v1
        register.argtypes, register.restype = [ctypes.c_void_p], ctypes.c_bool
        assert not register(None) and not register(pointer + 1)
        wrong_thread = []
        worker = threading.Thread(target=lambda: wrong_thread.append(register(pointer)))
        worker.start()
        worker.join(3)
        assert wrong_thread == [False]
        if mode == 'cached':
            original = QAccessible.queryAccessibleInterface(app)
        assert register(pointer) == (mode == 'helper')
        assert not register(pointer)
    root = QAccessible.queryAccessibleInterface(app)
    assert root and root.object() == app and root.role() == QAccessible.Application
    if mode == 'cached':
        assert root == original

    def settle():
        for _ in range(12):
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def children():
        settle()
        nodes = [root.child(i) for i in range(root.childCount())]
        assert all(node and root.indexOfChild(node) == i for i, node in enumerate(nodes))
        assert root.child(len(nodes)) is None
        return nodes

    def focused_commands(node):
        result = int(node.text(QAccessible.Name) == 'Command' and node.state().focused)
        for i in range(node.childCount()):
            result += focused_commands(node.child(i))
        return result

    engine = QQmlApplicationEngine()
    scene = b"""
        import QtQuick
        import QtQuick.Controls
        ApplicationWindow {
            visible: true
            width: 320
            height: 200
            Button { objectName: "anchor"; text: "Anchor"; Accessible.name: "Anchor" }
            Popup {
                objectName: "popup"
                popupType: Popup.Window
                width: 160
                height: 70
                focus: true
                closePolicy: Popup.NoAutoClose
                enter: Transition {}
                exit: Transition {}
                contentItem: Button { text: "Command"; Accessible.name: "Command"; focus: true }
            }
        }
    """
    with tempfile.NamedTemporaryFile(suffix='.qml') as qml:
        qml.write(scene)
        qml.flush()
        engine.load(QUrl.fromLocalFile(qml.name))
    assert len(children()) == 1
    expected = int(mode in ('helper', 'bridge'))
    for _ in range(6):
        page, = engine.rootObjects()
        assert QMetaObject.invokeMethod(page.findChild(QObject, 'popup'), 'open')
        assert len(children()) == 1 + expected and focused_commands(root) == expected
        popup, = (w for w in app.topLevelWindows() if w.type() == Qt.Popup and w.isVisible())
        node = popup.accessibleRoot()
        assert popup.transientParent() and node.parent().object() == app
        assert (root.indexOfChild(node) >= 0) == bool(expected)
        page, = engine.rootObjects()
        assert QMetaObject.invokeMethod(page.findChild(QObject, 'popup'), 'close')
        assert len(children()) == 1

    page, = engine.rootObjects()
    orphan = QQuickWindow()
    orphan.setFlags(Qt.Popup)
    orphan.show()
    assert len(children()) == 1
    orphan.setTransientParent(page)
    assert len(children()) == 1 + expected
    orphan.setTransientParent(None)
    assert len(children()) == 1
    orphan.hide()

    class NestedRoot(QQuickWindow):
        def accessibleRoot(self):
            window, = engine.rootObjects()
            return QAccessible.queryAccessibleInterface(window.findChild(QObject, 'anchor'))

    nested = NestedRoot()
    nested.setFlags(Qt.Popup)
    nested.setTransientParent(page)
    nested.show()
    assert len(children()) == 1
    assert nested.accessibleRoot().parent().object() != app
    nested.hide()
    print(json.dumps(dict(mode=mode, cycles=6, command_reachable=bool(expected))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--library', type=Path, help='Test only the first-party library with stock Qt')
    source.add_argument('--prefix', type=Path, help='Also validate and exercise a sealed candidate')
    parser.add_argument('--case', choices=['stock', 'helper', 'cached', 'foreign', 'bridge'], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not __debug__:
        parser.error('verification requires assertions')
    if args.case:
        assert args.library and os.environ.get('QT_QPA_PLATFORM') == 'offscreen'
        return verify_case(args.case, args.library)

    import qt_runtime
    library = args.library or args.prefix/'lib'/qt_runtime.GUI_NOTIFY_FILE
    library = library.resolve(strict=True)
    qt_runtime.verify_gui_notify(library)
    cases = ['stock', 'helper', 'cached', 'foreign']
    if args.prefix:
        cases.append('bridge')
    for case in cases:
        with tempfile.TemporaryDirectory() as work:
            env = dict(PATH='/usr/bin:/bin', LC_ALL='C.UTF-8', HOME=work, TMPDIR=work,
                       XDG_RUNTIME_DIR=work, XDG_CACHE_HOME=work, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONDONTWRITEBYTECODE='1')
            if case == 'bridge':
                env[qt_runtime.PREFIX_ENV] = str(args.prefix.resolve(strict=True))
                env, _ = qt_runtime.prepare(env, 'luma')
                env['LUMA_SHELL_INPUT_RECEIPTS'] = '1'
            subprocess.run([ROOT/'.local/venv/bin/python', '-IB', Path(__file__).resolve(),
                            '--case', case, '--library', library], cwd=work, env=env, check=True, timeout=15)


if __name__ == '__main__':
    main()
