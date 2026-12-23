"""Exercise local calendar labels without changing the system clock."""
import os
from pathlib import Path
import sys
from datetime import datetime

os.environ['TZ'] = 'America/New_York'
from PySide6.QtCore import QDateTime, QLocale, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'files'))
from menu_translations import FilesTranslator


def main():
    app = QGuiApplication(['file-dates', '-platform', 'offscreen'])
    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(ROOT/'files/FileDate.qml')))
    clock = component.create()
    assert clock, component.errorString()
    clock.setProperty('region', QLocale('C'))
    for now, previous in [(datetime(2027, 1, 1), datetime(2026, 12, 31, 23, 59)),
                          (datetime(2026, 3, 9), datetime(2026, 3, 8, 0, 5)),
                          (datetime(2026, 11, 2), datetime(2026, 11, 1, 0, 5))]:
        clock.setProperty('reference', QDateTime(now))
        assert clock.label(previous.timestamp()*1000, 'old') == previous.strftime('Yesterday, %H:%M')
        assert clock.label(now.timestamp()*1000, 'old') == 'Today, 00:00'
        assert clock.compactLabel(previous.timestamp()*1000, 'old') == 'Yesterday'
        assert clock.compactLabel(now.timestamp()*1000, 'old') == 'Today'
        assert clock.compactLabel(None, '—') == '—'
        assert clock.compactLabel(0, '1970') == '1969-12-31'
        assert clock.label(None, '—') == '—'
        assert clock.label(0, '1970') == '1970'
    translator = FilesTranslator(app)
    app.installTranslator(translator)
    clock.setProperty('region', QLocale('zh_CN'))
    assert clock.label(previous.timestamp()*1000, 'old') == '昨天 00:05'
    assert clock.label(now.timestamp()*1000, 'old') == '今天 00:00'
    older = datetime(2026, 10, 30, 9, 12)
    assert clock.label(older.timestamp()*1000, 'old') == '2026/10/30 09:12'
    assert clock.compactLabel(previous.timestamp()*1000, 'old') == '昨天'
    assert clock.compactLabel(now.timestamp()*1000, 'old') == '今天'
    assert clock.compactLabel(older.timestamp()*1000, 'old') == '2026/10/30'
    print('Year boundary, short and long days, missing dates and Chinese labels passed')


if __name__ == '__main__':
    main()
