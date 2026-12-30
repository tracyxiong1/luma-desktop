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

    def wheel(point, pixels=-4):
        event = QWheelEvent(QPointF(point), QPointF(window.mapToGlobal(point)), QPoint(0, pixels),
                            QPoint(), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QGuiApplication.sendEvent(window, event)
        QTest.qWait(20)

    def sample(point):
        frame = window.grabWindow()
        return frame.pixelColor(point * window.devicePixelRatio()).name()

    if args.edge_return:
        window.resize(740, 360)
        QTest.qWait(300)
        info = ui()
        row = info['applications']
        sidebar = QPoint(round(row['x'] + 12), round(row['y'] + row['height']/2))
        QTest.mouseMove(window, QPoint(10, 10))
        for key, point in [('content_y', QPoint(480, 250)), ('sidebar_y', sidebar)]:
            wheel(point, 2000)
            QTest.qWait(450)
            assert ui()[key] == 0
            initial = window.grabWindow()
            wheel(point, 47)
            samples = []
            for _ in range(40):
                offset = -ui()[key]
                if samples and offset == 0:
                    break
                if not samples or samples[-1] != offset:
                    samples.append(offset)
                QTest.qWait(10)
            QTest.qWait(300)
            print(key, samples, flush=True)
            assert len(samples) >= 3 and samples[0] > 0 and ui()[key] == 0
            assert all(y == round(y) for y in samples), samples
            assert window.grabWindow() == initial, key
        return

    if args.corners:
        args.corners.mkdir(parents=True, exist_ok=True)
        dark = ui()["dark"]
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         QPoint(round(dark["x"]+dark["width"]/2), round(dark["y"]+dark["height"]/2)))
        QTest.qWait(100)
        assert ui()["scheme"] == "dark"
        QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
        for letter in "hot corners":
            QTest.keyClick(window, letter)
        QTest.qWait(150)
        QTest.keyClick(window, Qt.Key_Return)
        QTest.qWait(150)
        assert ui()["hot_corners"][0]["action"]["focused"]
        for i in range(3):
            QTest.keyClick(window, Qt.Key_Tab)
        for step, width in enumerate((740, 480, 320, 740)):
            window.resize(width, 360)
            QTest.qWait(200)
            info = ui()
            assert info["chrome"]["displayCaption"] == "Appearance"
            assert info["chrome"]["caption"] == "System Settings"
            box = info["hot_corners"][3]["action"]
            clip = info["viewport"]
            modifier = info["hot_corners"][3]["modifier"]
            assert window.grabWindow().save(str(args.corners / f"dark-{step}-{width}.png"))
            assert box["focused"]
            for item in (box, modifier):
                for axis, extent in (("x", "width"), ("y", "height")):
                    assert clip[axis] <= item[axis] < item[axis]+item[extent] <= clip[axis]+clip[extent], item
            if width < 740:
                assert box["y"] + box["height"] < modifier["y"]
            else:
                assert box["x"] + box["width"] < modifier["x"]
            if width == 320:
                current = 3
                for index in (2, 1, 0, 1, 2, 3):
                    if index < current:
                        QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
                    else:
                        QTest.keyClick(window, Qt.Key_Tab)
                    QTest.qWait(80)
                    current = index
                    row = ui()["hot_corners"][index]
                    assert row["action"]["focused"]
                    assert row["action"]["y"] >= clip["y"] + 16, row
                    end = row["modifier"]["y"] + row["modifier"]["height"]
                    assert end <= clip["y"] + clip["height"], row
                window.resize(320, 148)
                QTest.qWait(180)
                info = ui()
                box, clip = info["hot_corners"][3]["action"], info["viewport"]
                assert box["focused"] and clip["y"] <= box["y"]
                assert box["y"] + box["height"] <= clip["y"] + clip["height"]
        return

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

    if args.selection:
        # At 1× the miniature is cached. Its outer ring must survive the
        # cache boundary, with no ring left on the previous selection.
        for name in ("light", "dark", "automatic", "light"):
            box = ui()[name]
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                             QPoint(round(box["x"] + box["width"]/2), round(box["y"] + 42)))
            QTest.mouseMove(window, QPoint(10, 10))
            QTest.qWait(150)
            info = ui()
            assert info["mode"] == ("auto" if name == "automatic" else name), info["mode"]
            frame = window.grabWindow()
            accent = QGuiApplication.palette().highlight().color()
            for option in ("light", "dark", "automatic"):
                card = info[option]
                x = card["x"] + card["width"]/2
                y = card["y"] + 1
                # Sample away from corners and outside the miniature itself.
                for edge in (y, y + 84):
                    row = [frame.pixelColor((QPointF(x + offset, edge) * window.devicePixelRatio()).toPoint())
                           for offset in (-32, 0, 32)]
                    assert all((pixel == accent) == (option == name) for pixel in row), (
                        name, option, edge, [c.name() for c in row], accent.name())
            print("appearance selection visible", name, window.devicePixelRatio())
        return

    if args.measure_preview:
        info = ui()
        frame = window.grabWindow()
        for mode, expected in (("light", (True, True)), ("dark", (False, False)), ("automatic", (True, False))):
            box = info[mode]
            center = QPointF(box["x"] + box["width"] / 2, box["y"] + 53)
            for dx, light in zip((-8, 8), expected):
                pixel = ((center + QPointF(dx, 0)) * window.devicePixelRatio()).toPoint()
                red = frame.pixelColor(pixel).red()
                assert (red > 230 if light else red < 60), (mode, pixel, red)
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

    # Fusion uses palette.dark while dragging. With an opaque sidebar that
    # can be the exact same colour as the track.
    if info["high_contrast"]:
        from PySide6.QtQuick import QQuickItem
        bars = [bar for bar in window.findChildren(QQuickItem)
                if bar.isVisible() and bar.inherits("QQuickScrollBar") and bar.height() > bar.width()]
        bar = min(bars, key=lambda item: item.mapToScene(QPointF()).x())
        thumb = bar.property("contentItem")

        def center():
            return thumb.mapToScene(QPointF(thumb.width()/2, thumb.height()/2)).toPoint()

        start = center()
        end = start + QPoint(0, 15)
        QTest.mousePress(window, Qt.LeftButton, pos=start)
        QTest.mouseMove(window, end)
        QTest.qWait(50)
        assert bar.property("pressed") and ui()["sidebar_y"] > info["sidebar_y"] + 4
        ink = sample(center())
        QTest.mouseRelease(window, Qt.LeftButton, pos=end)
        print("sidebar thumb pressed", ink, "background", base)
        assert ink != base, (ink, base)

    # Open a page that has not been laid out yet. A focused control can
    # still be entirely below the viewport after the first search.
    def focused(key):
        current = ui()
        box, clip = current["wallpaper"][key], current["viewport"]
        assert current["section"] == "wallpaper" and box["focused"], (key, box)
        assert window.activeFocusItem().property("visualFocus"), key
        for axis, extent in (("x", "width"), ("y", "height")):
            assert clip[axis] <= box[axis] < box[axis] + box[extent] <= clip[axis] + clip[extent], (key, box, clip)
        return box

    choice = "desktop_item_order_control"

    def search_order():
        QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
        for letter in "sort desktop items":
            QTest.keyClick(window, letter)
        QTest.qWait(100)
        assert ui()["finder"]["visible"]
        QTest.keyClick(window, Qt.Key_Return)
        QTest.qWait(200)
        focused(choice)

    def scroll_away_and_resize(key, width):
        focused(key)
        wheel(QPoint(480, 165), round(ui()["content_y"]))
        QTest.qWait(350)
        assert ui()["content_y"] == 0
        window.resize(width, 240)
        QTest.qWait(150)
        info = ui()
        target, clip = info["wallpaper"][key], info["viewport"]
        assert target["focused"] and target["y"] >= clip["y"] + clip["height"], target
        assert info["content_y"] == 0, info["content_y"]

    window.resize(740, 240)
    QTest.qWait(150)
    search_order()
    # A one-pixel resize after scrolling must not recall an offscreen row.
    # Tab and a fresh search should both resume keyboard navigation.
    scroll_away_and_resize(choice, 741)
    QTest.keyClick(window, Qt.Key_Tab)
    QTest.qWait(100)
    scroll_away_and_resize("desktop_calendar", 740)
    search_order()
    QTest.keyClick(window, Qt.Key_Tab)
    QTest.qWait(100)
    focused("desktop_calendar")
    window.resize(320, 240)
    QTest.qWait(200)
    focused("desktop_calendar")
    QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
    QTest.qWait(100)
    box = focused(choice)
    before = ui()
    point = QPoint(round(box["x"] + 6), round(box["y"] + box["height"] / 2))

    def choice_colors(left):
        # Sample the face and the solid area to the left of the chevrons.
        return sample(left), sample(left + QPoint(round(box["width"]) - 25, 0))

    QTest.mouseMove(window, QPoint(10, 10))
    idle = choice_colors(point)
    QTest.mouseMove(window, point)
    hover = choice_colors(point)
    wheel(point, 4)
    track = point + QPoint(0, 4)
    moving = choice_colors(track)
    QTest.qWait(350)
    settled = choice_colors(track)
    assert ui()["content_y"] == before["content_y"] - 4
    assert (moving, settled) == (idle, hover), (idle, hover, moving, settled)
    assert all(a != b for a, b in zip(idle, hover)), (idle, hover)
    print("choice idle, hover, moving, settled", idle, hover, moving, settled)

    QTest.mouseMove(window, QPoint(10, 10))
    QTest.keyClick(window, Qt.Key_Space)
    QTest.qWait(100)
    popup = ui()["wallpaper"]
    assert popup["desktop_item_order_popup"] and popup["desktop_item_order_highlighted"] >= 0
    QTest.keyClick(window, Qt.Key_Down)
    preview = ui()["wallpaper"]
    assert preview["desktop_item_order_popup"]
    assert preview["desktop_item_order_highlighted"] == popup["desktop_item_order_highlighted"] + 1
    assert preview["desktop_item_order"] == before["wallpaper"]["desktop_item_order"]
    QTest.keyClick(window, Qt.Key_Escape)
    QTest.qWait(100)
    focused(choice)
    closed = ui()["wallpaper"]
    assert not closed["desktop_item_order_popup"]
    assert closed["visible_order"] == closed["desktop_item_order"] == before["wallpaper"]["desktop_item_order"]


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
modes.add_argument("--edge-return", action="store_true")
modes.add_argument("--corners", type=Path, help="check dark Hot Corners at compact widths and save captures")
modes.add_argument("--without-log", action="store_true",
                   help="check scrolling without building the diagnostics map")
modes.add_argument("--selection", action="store_true", help="check the visible outline of the selected appearance")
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
