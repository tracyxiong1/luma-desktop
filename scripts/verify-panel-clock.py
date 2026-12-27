#!/usr/bin/env python3
"""Check the real panel clock at local day boundaries without changing system time."""
import json
from pathlib import Path

from PySide6.QtGui import QGuiApplication, QFont, QFontMetricsF
from PySide6.QtCore import QDate, QDateTime, QLocale, QTime, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine

from appearance_preferences import TOKENS_PATH
from typography import configure


def main():
    app = QGuiApplication(["clock-test", "-platform", "offscreen"])
    fonts, profile = configure(app, json.loads(TOKENS_PATH.read_bytes()))
    assert profile['status'] == 'ready', profile['error']
    engine = QQmlEngine()
    source = Path(__file__).resolve().parents[1]/'shell/PanelClock.qml'
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(source)))
    font = QFont(fonts['ui'])
    font.setPixelSize(13)
    font.setWeight(QFont.Medium)
    font.setFeature(QFont.Tag.fromString("tnum"), 1)
    # Supply the final font during construction, as TopPanel does. A late
    # remeasure must not repair a missing or clipped first frame.
    clock = component.createWithInitialProperties({
        'compact': False, 'displayFont': font, 'region': QLocale('en_US'),
        'dateTimeBudget': 150, 'instant': QDateTime(QDate(2026, 12, 20), QTime(15, 7)),
    })
    assert clock, component.errorString()
    metrics = QFontMetricsF(font)
    initial_width = clock.property('reservedWidth')
    assert clock.property('showWeekday') and initial_width == clock.property('datedWidth')
    assert ' '.join(clock.property('text').split()) == 'Sun Dec 20 3:07 PM'
    assert metrics.horizontalAdvance(clock.property('text')) <= initial_width <= 150, initial_width
    print('Initial width', initial_width, font.family(), font.pixelSize())
    clock.setProperty('dateTimeBudget', 0)
    assert clock.property('reservedWidth') == initial_width
    larger = QFont(font)
    larger.setPixelSize(14)
    clock.setProperty('displayFont', larger)
    assert clock.property('reservedWidth') > initial_width, 'clock must remeasure when only the font changes'
    clock.setProperty('displayFont', font)
    assert clock.property('reservedWidth') == initial_width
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
        for today in (QDate(2027, 1, 1), QDate(2028, 2, 29), QDate(2026, 3, 8), QDate(2026, 11, 1)):
            clock.setProperty('instant', QDateTime(today, QTime(0, 5)))
            current = (today.dayOfWeek() - region.firstDayOfWeek().value) % 7
            assert clock.property('weekIndex') == current
            for index in range(7):
                day = clock.weekDay(index)
                assert day.date() == today.addDays(index-current), (name, today, index, day)
        assert clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(15, 7)))
        assert ' '.join(clock.property('text').split()) == expected, clock.property('text')
        date = QLocale(name).toString(QDate(2026, 12, 20), QLocale.LongFormat)
        assert clock.property('fullDate') == date
        clock.setProperty('compact', True)
        assert clock.property('fullDate') == date
        assert clock.property('text') == '15:07'
        compact_width = clock.property('reservedWidth')
        assert metrics.horizontalAdvance('15:07') <= compact_width
        clock.setProperty('displayFont', larger)
        assert clock.property('reservedWidth') > compact_width, (name, 'numeric clock did not grow')
        clock.setProperty('displayFont', font)
        assert clock.property('reservedWidth') == compact_width
        clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(9, 59)))
        assert clock.property('text') == '09:59' and clock.property('reservedWidth') == compact_width
        clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(15, 7)))
        clock.setProperty('compactBudget', 96)
        localized_width = clock.property('reservedWidth')
        for hour in range(24):
            time = QTime(hour, 59)
            clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), time))
            label = clock.property('text')
            assert label == region.toString(time, QLocale.ShortFormat), (name, label)
            assert metrics.horizontalAdvance(label) <= localized_width <= 96
            assert clock.property('reservedWidth') == localized_width
        clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(15, 7)))
        clock.setProperty('compactBudget', localized_width - 1)
        assert clock.property('text') == '15:07'
        clock.setProperty('compactBudget', 0)
        clock.setProperty('compact', False)
        assert ' '.join(clock.property('text').split()) == expected
        width = clock.property('reservedWidth')
        prefix = clock.property('datePrefix')
        for hour in range(24):
            for minute in (0, 59):
                clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(hour, minute)))
                text = clock.property('text')
                assert prefix == clock.property('datePrefix')
                time_text = clock.property('timeText')
                assert text == prefix + time_text
                assert metrics.horizontalAdvance(prefix) + metrics.horizontalAdvance(time_text) <= width
                assert clock.property('reservedWidth') == width and metrics.horizontalAdvance(text) <= width, (name, text, width)
        # Crossing midnight must not move the adjacent status targets.
        for day in range(366):
            today = QDate(2026, 1, 1).addDays(day)
            clock.setProperty('instant', QDateTime(today, QTime(23, 59)))
            actual = clock.property('reservedWidth')
            assert actual == width, (name, today, actual, width)
            assert metrics.horizontalAdvance(clock.property('text')) <= actual, (name, today)
        clock.setProperty('instant', QDateTime(QDate(2026, 12, 20), QTime(23, 59)))
        # A long localized date can exceed the panel allowance even above 720px.
        full_width = clock.property('datedWidth')
        clock.setProperty('dateTimeBudget', full_width)
        assert clock.property('showDate') and clock.property('reservedWidth') == full_width
        clock.setProperty('dateTimeBudget', full_width - 1)
        assert clock.property('showDate') and not clock.property('showWeekday')
        assert clock.property('fullDate') == date
        short_width = clock.property('shortDateWidth')
        assert localized_width < short_width < full_width
        assert clock.property('reservedWidth') == short_width
        clock.setProperty('dateTimeBudget', short_width - 1)
        assert not clock.property('showDate') and clock.property('fullDate') == date
        assert clock.property('text') == region.toString(QTime(23, 59), QLocale.ShortFormat)
        assert clock.property('reservedWidth') == localized_width
        clock.setProperty('dateTimeBudget', width)
        assert clock.property('showDate') and clock.property('reservedWidth') == width
        clock.setProperty('dateTimeBudget', 0)
        print(name, 'stable width', width, 'time only', localized_width)
    # These locales used to lose the date for part of the year at 720px.
    clock.setProperty('dateTimeBudget', 150)
    for name, pattern in (('zh_TW', 'M月d日'), ('es_MX', 'd MMM'), ('en_CA', 'MMM d')):
        region = QLocale(name)
        clock.setProperty('region', region)
        width = clock.property('reservedWidth')
        assert width <= 150
        for offset in range(366):
            day = QDate(2028, 1, 1).addDays(offset)
            clock.setProperty('instant', QDateTime(day, QTime(23, 59)))
            assert clock.property('reservedWidth') == width, (name, day)
            assert clock.property('showDate') and not clock.property('showWeekday')
            assert metrics.horizontalAdvance(clock.property('text')) <= width, (name, day)
            assert clock.property('datePrefix') == region.toString(day, pattern) + '  '
            assert clock.property('fullDate') == region.toString(day, QLocale.LongFormat)
        print(name, 'stable month and day', width)
    clock.setProperty('region', QLocale('en_US'))
    clock.setProperty('dateTimeBudget', 150)
    assert clock.property('showDate')
    enlarged = QFont(font)
    enlarged.setPixelSize(18)
    clock.setProperty('displayFont', enlarged)
    assert not clock.property('showWeekday') and not clock.property('numericOnly')
    assert clock.property('reservedWidth') <= 150
    assert ' '.join(clock.property('timeText').split()) == '11:59 PM'
    clock.setProperty('displayFont', font)
    assert clock.property('showDate')
    assert clock.property('showWeekday')
    print('150px budget adapts to font changes')
    for hour, minute, label in ((23, 59, 'Thu Dec 31 11:59 PM'), (0, 0, 'Fri Jan 1 12:00 AM'),
                                (12, 0, 'Fri Jan 1 12:00 PM')):
        date = QDate(2026, 12, 31) if hour == 23 else QDate(2027, 1, 1)
        clock.setProperty('instant', QDateTime(date, QTime(hour, minute)))
        assert ' '.join(clock.property('text').split()) == label
        assert clock.property('fullDate') == QLocale('en_US').toString(date, QLocale.LongFormat)
        print(clock.property('text'))


if __name__ == '__main__':
    main()
