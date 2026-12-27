#!/usr/bin/env python3
"""Offscreen Qt dispatch and GIL regression. No compositor input is generated."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time


def run_in_private_process(args):
    """The product launcher pins Qt before Python imports any Qt modules."""
    import qt_runtime
    if args.sdk is None:
        raise ValueError('Pass --sdk pointing to the locked public Qt SDK')
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory() as work:
        private = Path(work)
        env = dict(PATH='/usr/bin:/bin', LC_ALL='C.UTF-8', HOME=work, TMPDIR=work,
                   XDG_RUNTIME_DIR=work, XDG_CACHE_HOME=work, QT_QPA_PLATFORM='offscreen',
                   QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONDONTWRITEBYTECODE='1')
        if args.prefix:
            env[qt_runtime.PREFIX_ENV] = str(args.prefix.resolve(strict=True))
        env, _ = qt_runtime.prepare(env, 'luma')
        libs = qt_runtime.runtime_libraries()
        include = args.sdk.resolve(strict=True) / 'include'
        gate = private / 'gate.so'
        subprocess.run(['/usr/bin/c++', '-std=c++17', '-O2', '-fPIC', '-fvisibility=hidden',
                        '-shared', '-pthread', '-Wl,-z,defs', '-Wl,-z,now', '-I' + str(include),
                        '-I' + str(include / 'QtCore'), str(root / 'tests/gui_notify_gate.cpp'),
                        '-L' + str(libs), '-l:libQt6Core.so.6', '-o', str(gate)],
                       check=True, cwd=work, env=env)
        env['LUMA_SHELL_INPUT_RECEIPTS'] = '1'
        cmd = [str(args.source / '.local/venv/bin/python'), '-B', '-I', str(Path(__file__).resolve()),
               '--source', str(args.source), '--gate', str(gate)]
        if args.legacy:
            cmd.append('--legacy')
        subprocess.run(cmd, check=True, timeout=20, cwd=work, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parents[1],
                        help='Luma sources for this release')
    parser.add_argument('--prefix', type=Path, help='Optional sealed Qt runtime prefix')
    parser.add_argument('--sdk', type=Path, help='Extracted public Qt SDK with matching version')
    parser.add_argument('--gate', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--legacy', action='store_true', help='Use a historical release for comparison')
    args = parser.parse_args()
    if not __debug__:
        parser.error('verification requires assertions')
    args.source = args.source.resolve(strict=True)
    sys.path[:0] = [str(args.source / 'scripts'), str(args.source / 'shell')]
    if not args.gate:
        return run_in_private_process(args)
    if os.environ.get('QT_QPA_PLATFORM') != 'offscreen' or os.environ.get('LUMA_SHELL_INPUT_RECEIPTS') != '1':
        parser.error('Run in a private, prepared offscreen Qt environment')

    import qt_runtime
    selection = qt_runtime.preload_python_gui()
    assert selection
    from PySide6 import __version__ as bindings
    from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, qVersion
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    if (args.source/'shell/input_receipts.py').is_file():
        from input_receipts import ReceiptApplication
    else:
        from desktop_package import activate
        activate()
        from luma.shell.input_receipts import ReceiptApplication
    import shiboken6

    class Application(ReceiptApplication):
        main_dispatch = 0
        loader_dispatch = 0

        def notify(self, receiver, event):
            if self._input_receipts is not None:
                if QThread.isMainThread():
                    self.main_dispatch += 1
                else:
                    self.loader_dispatch += 1
            return super().notify(receiver, event)

    app = Application([])
    assert app.platformName() == 'offscreen'
    # Offscreen does not load the Wayland client. Open the selected client
    # explicitly, as verify-shell-entry-observers.py does.
    lib = Path(selection['library']).parent
    client = (lib / 'libQt6WaylandClient.so.6').resolve(strict=True)
    wayland = ctypes.CDLL(str(client), mode=os.RTLD_GLOBAL | os.RTLD_NOW)
    wayland.luma_input_diagnostics.argtypes = []
    wayland.luma_input_diagnostics.restype = ctypes.c_char_p

    def depth():
        diag = json.loads(wayland.luma_input_diagnostics())
        assert not diag['disabled'] and not app.input_receipts_failed()
        assert app.input_receipt() == ''
        return diag['scope_depth']

    app.install_input_receipts()
    bridge = app.popup_input_bridge()
    if args.legacy:
        function = bridge.library.luma_input_deliver_notify_v1
        target = client
    else:
        function = bridge._notify
        target = lib / qt_runtime.GUI_NOTIFY_FILE
        assert qt_runtime.digest(target) == os.environ[qt_runtime.GUI_NOTIFY_SHA256_ENV]
    address = ctypes.cast(function, ctypes.c_void_p).value
    for line in Path('/proc/self/maps').read_text().splitlines():
        first, last = (int(x, 16) for x in line.split()[0].split('-'))
        if first <= address < last:
            assert Path(line.split(maxsplit=5)[5]) == target
            break
    else:
        raise AssertionError('notify address is not mapped')
    for name, path in (('libQt6Gui.so', Path(selection['library'])), ('libQt6WaylandClient.so', client)):
        assert [p for p, _, _ in qt_runtime.mapped_qt_libraries(name)] == [str(path)]
    assert len(qt_runtime.mapped_qt_libraries('libQt6Core.so')) == 1

    # A synchronous delivery waits for a Python worker to perform a bounded
    # acknowledgement. The worker cannot progress while notify holds the GIL.
    gate = ctypes.CDLL(str(args.gate.resolve()))
    gate.gate_create.argtypes, gate.gate_create.restype = [], ctypes.c_void_p
    # Only the acknowledgement must hold the GIL. A CDLL acknowledgement
    # already in flight could otherwise complete after the GUI takes the GIL.
    acknowledge = ctypes.PyDLL(str(args.gate.resolve())).gate_acknowledge
    acknowledge.argtypes, acknowledge.restype = [], ctypes.c_bool
    receiver = shiboken6.wrapInstance(gate.gate_create(), QObject)
    event = QEvent(QEvent.User)
    application_ptr, receiver_ptr, event_ptr = (
        shiboken6.getCppPointer(value)[0] for value in (app, receiver, event))
    assert not function(receiver_ptr, receiver_ptr, event_ptr)
    assert not function(application_ptr, None, event_ptr)
    assert not function(application_ptr, receiver_ptr, None)
    result = dict(pyside=bindings, qt=qVersion(), notify=target.name,
                  gui_sha256=selection['sha256'], wayland_sha256=qt_runtime.digest(client),
                  notify_sha256=qt_runtime.digest(target), old_export_present=hasattr(wayland, 'luma_input_deliver_notify_v1'))
    for label, dispatch in [('python_base', QGuiApplication.notify), ('receipts', Application.notify)]:
        ready, stop = threading.Event(), threading.Event()
        acknowledgements = []

        def worker():
            ready.set()
            while not stop.is_set():
                if acknowledge():
                    acknowledgements.append(True)
                    break
                time.sleep(0.001)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            assert ready.wait(2)
            before = time.monotonic()
            delivered = dispatch(app, receiver, event)
            elapsed = time.monotonic() - before
        finally:
            stop.set()
            thread.join(2)
        assert not thread.is_alive()
        result[label] = dict(delivered=delivered, worker_progress=bool(acknowledgements),
                             elapsed_ms=round(elapsed * 1000, 2))
        assert delivered == bool(acknowledgements)
        assert depth() == 0
    assert result['receipts']['worker_progress']

    depths = []

    class Nested(QObject):
        def event(self, incoming):
            if incoming.type() != QEvent.User:
                return super().event(incoming)
            depths.append(depth())
            if len(depths) == 1:
                assert QCoreApplication.sendEvent(self, QEvent(QEvent.User))
                depths.append(depth())
            return True

    nested = Nested()
    assert QCoreApplication.sendEvent(nested, QEvent(QEvent.User))
    depths.append(depth())
    assert depths == [1, 2, 1, 0]
    result['unauthorized_nested_scopes'] = depths

    with TemporaryDirectory() as directory:
        files = [Path(directory) / f'Dock{i}.qml' for i in range(12)]
        for n, qml in enumerate(files):
            qml.write_text('import QtQuick\nItem { property int probe: %d }\n' % n)
        gate.load_receiver.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        gate.load_receiver.restype = ctypes.c_void_p
        engine = QQmlApplicationEngine()
        scopes = []
        engine.objectCreated.connect(lambda *_: scopes.append(depth()))
        before = app.loader_dispatch
        for n, qml in enumerate(files):
            address = gate.load_receiver(shiboken6.getCppPointer(engine)[0], os.fsencode(qml))
            command = shiboken6.wrapInstance(address, QObject)
            assert QCoreApplication.sendEvent(command, QEvent(QEvent.User))
            assert len(engine.rootObjects()) == n + 1
            assert engine.rootObjects()[-1].property('probe') == n
            assert depth() == 0
            app.processEvents()
        assert scopes == [1] * len(files), scopes
        assert app.loader_dispatch > before
        result.update(synchronous_qml=len(scopes), object_created_scopes=scopes, main_dispatch=app.main_dispatch,
                      loader_dispatch=app.loader_dispatch - before)
        del command, engine
    app.processEvents()
    assert depth() == 0
    print(json.dumps(result, indent=2), flush=True)


if __name__ == '__main__':
    main()
