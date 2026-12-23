#!/usr/bin/env python3
"""Check painted Settings hover states with software rendering and pixel wheels."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time
from tempfile import TemporaryDirectory

from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QWheelEvent
from PySide6.QtTest import QTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "settings"))
import main


def check(window):
    def ui():
        window.record()
        return json.loads(state.read_text())["ui"]

    def wheel(point):
        event = QWheelEvent(QPointF(point), QPointF(window.mapToGlobal(point)), QPoint(0, -4),
                            QPoint(), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QGuiApplication.sendEvent(window, event)
        QTest.qWait(20)

    def sample(point):
        return window.grabWindow().pixelColor(point).name()

    if args.without_log:
        from PySide6.QtQml import qmlContext
        displays = qmlContext(window).contextProperty("displays")
        view = window.activePage().property("contentItem")
        start = view.property("contentY")
        wheel(QPoint(480, 250))
        QTest.qWait(350)
        window.record()
        assert view.property("contentY") == start + 4
        assert not displays.ui and not state.exists()
        print("scroll without diagnostics", start, view.property("contentY"))
        return

    if args.measure_preview:
        view = window.activePage().property("contentItem")
        digest = hashlib.sha256()
        samples = []
        for i in range(330):
            offset = abs(i % 60 - 30)
            view.setProperty("contentY", offset)
            start = time.thread_time_ns()
            image = window.grabWindow()
            elapsed = time.thread_time_ns() - start
            assert not image.isNull() and view.property("contentY") == offset
            if i >= 30:
                samples.append(elapsed / 1e6)
            if i < 60:
                digest.update(image.constBits())
        print("preview grab CPU ms median, p95, first cycle SHA256",
              statistics.median(samples), sorted(samples)[284], digest.hexdigest())
        view.setProperty("contentY", 0)
        QTest.qWait(100)

    box = ui()["contrast_control"]
    point = QPoint(round(box["x"] + box["width"] - 21), round(box["y"] + box["height"] / 2))
    QTest.mouseMove(window, QPoint(10, 10))
    QTest.qWait(30)
    idle = sample(point)
    QTest.mouseMove(window, point)
    QTest.qWait(30)
    hover = sample(point)
    wheel(point)
    delta = window.activePage().property("contentItem").property("contentY")
    assert 0 < delta < 10, delta
    track = point - QPoint(0, round(delta))
    moving = sample(track)
    QTest.qWait(350)
    assert json.loads(state.read_text())["ui"]["content_y"] == delta
    settled = sample(track)
    print("switch idle, hover, moving, settled", idle, hover, moving, settled)
    if not args.normal_contrast:
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, track)
    window.resize(740, 360)
    QTest.qWait(300)
    info = ui()
    assert info["high_contrast"] == (not args.normal_contrast) and info["sidebar_limit"] > 0, info["sidebar_limit"]
    row = info["applications"]
    point = QPoint(round(row["x"] + row["width"] - 10), round(row["y"] + row["height"] / 2))
    base = sample(point)
    QTest.mouseMove(window, point)
    QTest.qWait(30)
    highlighted = sample(point)
    wheel(point)
    assert ui()["sidebar_y"] > info["sidebar_y"]
    scrolling = sample(point)
    QTest.qWait(350)
    restored = sample(point)
    print("sidebar idle, hover, moving, settled", base, highlighted, scrolling, restored)
    assert base != highlighted and scrolling == base and restored == highlighted
    assert idle != hover and moving == idle and settled == hover


def show(window, *args, **kwargs):
    window.setProperty("section", "appearance")
    window.resize(740, 520)
    window.show()

    def run():
        try:
            check(window)
            passed.append(True)
        finally:
            QGuiApplication.quit()

    QTimer.singleShot(400, run)


parser = argparse.ArgumentParser()
parser.add_argument("--normal-contrast", action="store_true")
modes = parser.add_mutually_exclusive_group()
modes.add_argument("--without-log", action="store_true",
                   help="check scrolling without building the diagnostics map")
modes.add_argument("--measure-preview", action="store_true",
                    help="measure software window grabs while scrolling over theme previews")
args = parser.parse_args()
with TemporaryDirectory() as directory:
    state = Path(directory) / "state.json"
    os.environ.update(HOME=directory, XDG_RUNTIME_DIR=directory, XDG_CONFIG_HOME=directory,
                      QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                      QT_QUICK_CONTROLS_HOVER_ENABLED="1",
                      LUMA_SETTINGS_STATE_LOG=str(state))
    if args.without_log:
        del os.environ["LUMA_SETTINGS_STATE_LOG"]
    passed = []
    main.show_window_with_work_area = show
    main.main()
    assert passed
