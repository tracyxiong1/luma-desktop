"""Check both ends of all three switch sizes in each desktop colour scheme."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class SwitchIndicatorTest(unittest.TestCase):
    def test_track_and_thumb(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def luminance(pixel):
    values = pixel.getRgbF()[:3]
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in values]
    return sum(v * w for v, w in zip(linear, (.2126, .7152, .0722)))


def probe():
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQuick import QQuickView

    root = Path(__file__).resolve().parents[1]
    app = QGuiApplication([])
    tokens = json.loads((root/'ui/tokens.json').read_text())
    view = QQuickView()
    view.setInitialProperties(dict(appearance=dict(highContrast=False, reduceMotion=True, tokens=dict(
        colors=tokens['colors']['light'], motion=tokens['motion'])), checked=False))
    view.setSource(QUrl.fromLocalFile(str(root/'ui/Luma/SwitchIndicator.qml')))
    item = view.rootObject()
    assert item, view.errors()
    view.show()
    for key in ('colors', 'highContrastColors'):
        for mode in ('light', 'dark'):
            for accent in tokens['accents'].values():
                colors = tokens[key][mode] | accent.get(key, {}).get(mode, {})
                item.setProperty('appearance', dict(highContrast=key == 'highContrastColors', reduceMotion=True,
                                                    tokens=dict(colors=colors, motion=tokens['motion'])))
                for width, height in ((30, 18), (32, 20), (34, 20)):
                    view.resize(width, height)
                    item.setSize(view.size())
                    for checked in (True, False):
                        item.setProperty('checked', checked)
                        frame = view.grabWindow()
                        thumb, track = [frame.pixelColor(round(x * view.devicePixelRatio()), frame.height() // 2)
                                        for x in (height/2, width - height/2)]
                        if checked:
                            thumb, track = track, thumb
                        assert thumb.name() == colors['onAccent' if checked else 'surface'], (mode, checked)
                        low, high = sorted(map(luminance, (track, thumb)))
                        assert (high + .05) / (low + .05) >= 3, (key, mode, thumb, track)
    view.close()


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
