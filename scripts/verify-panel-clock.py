#!/usr/bin/env python3
"""Check the real panel clock at local day boundaries without changing system time."""
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QDate, QDateTime, QLocale, QTime, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine


def main():
    app = QCoreApplication([])
    engine = QQmlEngine()
    source = Path(__file__).resolve().parents[1]/'shell/PanelClock.qml'
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(source)))
    clock = component.createWithInitialProperties({'compact': False})
    assert clock, component.errorString()
    history_component = QQmlComponent(engine, QUrl.fromLocalFile(str(source.with_name('NotificationTime.qml'))))
    history = history_component.create()
    assert history and not history.property('running'), history_component.errorString()
    reference = QDateTime(QDate(2027, 1, 1), QTime(0, 10))
    history.setProperty('instant', reference)
    for seconds, expected_age in ((-5, 'now'), (59, 'now'), (60, '1m ago'),
                                  (3599, '59m ago'), (3600, 'Yesterday')):
        assert history.label(reference.addSecs(-seconds)) == expected_age
    print('Notification age thresholds and previous calendar year passed')
    for name, expected in (
        ('C', 'Sun Dec 20 15:07'),
        ('en_US', 'Sun Dec 20 3:07 PM'),
        ('en_GB', 'Sun 20 Dec 15:07'),
        ('zh_CN', '12月20日 周日 15:07'),
        ('ja_JP', '12月20日 日 15:07'),
        ('ko_KR', '12월 20일 일 오후 3:07'),
    ):
        region = QLocale(name)
        history.setProperty('region', region)
        history.setProperty('instant', QDateTime(QDate(2027, 1, 1), QTime(15, 7)))
        for received in (reference, reference.addSecs(17*3600)):
            assert history.label(received) == region.toString(received.time(), QLocale.ShortFormat)
        older = reference.addDays(-2)
        assert history.label(older) == region.toString(older.date(), QLocale.ShortFormat)
        assert clock.setProperty('region', region)
        assert clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(15, 7)))
        assert ' '.join(clock.property('text').split()) == expected, clock.property('text')
        date = QLocale(name).toString(QDate(2026, 12, 20), QLocale.LongFormat)
        assert clock.property('fullDate') == date
        clock.setProperty('compact', True)
        assert clock.property('fullDate') == date
        assert clock.property('text') == '15:07'
        clock.setProperty('compact', False)
        assert ' '.join(clock.property('text').split()) == expected
        print(name, clock.property('text'))
    clock.setProperty('region', QLocale('en_US'))
    for hour, minute, label in ((23, 59, 'Thu Dec 31 11:59 PM'), (0, 0, 'Fri Jan 1 12:00 AM'),
                                (12, 0, 'Fri Jan 1 12:00 PM')):
        date = QDate(2026, 12, 31) if hour == 23 else QDate(2027, 1, 1)
        clock.setProperty('instant', QDateTime(date, QTime(hour, minute)))
        assert ' '.join(clock.property('text').split()) == label
        assert clock.property('fullDate') == QLocale('en_US').toString(date, QLocale.LongFormat)
        print(clock.property('text'))


if __name__ == '__main__':
    main()
