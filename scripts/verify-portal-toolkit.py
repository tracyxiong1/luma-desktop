#!/usr/bin/env python3
"""Observe system color scheme through Qt's standard Wayland portal platform theme."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess

from qt_runtime import preload_python_gui, prepare

ROOT = Path(__file__).resolve().parents[1]


def observe(expected):
    preload_python_gui()
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication([])
    hints = app.styleHints()
    observed = []

    def capture():
        scheme = hints.colorScheme().name
        if observed and scheme == observed[-1]:
            return
        observed.append(scheme)
        print(json.dumps(dict(pid=os.getpid(), scheme=scheme, seen=datetime.now().isoformat())), flush=True)
        if observed != expected[:len(observed)]:
            app.exit(1)
        elif observed == expected:
            app.quit()

    hints.colorSchemeChanged.connect(capture)
    QTimer.singleShot(0, capture)
    QTimer.singleShot(180_000, lambda: app.exit(2))
    return app.exec()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('session', type=Path)
    parser.add_argument('schemes', nargs='+', choices=['Light', 'Dark'])
    parser.add_argument('--observe', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.observe:
        return observe(args.schemes)
    session = json.loads(args.session.read_text())
    env, _ = prepare(dict(os.environ, DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                          XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display']), 'luma')
    env.update(QT_QPA_PLATFORM='wayland', QT_QPA_PLATFORMTHEME='xdgdesktopportal')
    command = [str(ROOT/'.local/venv/bin/python'), str(Path(__file__).resolve()),
               '--observe', str(args.session), *args.schemes]
    return subprocess.run(command, env=env, timeout=185).returncode


if __name__ == '__main__':
    raise SystemExit(main())
