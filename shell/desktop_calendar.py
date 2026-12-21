"""A month view that follows the session's local date and locale."""
from calendar import Calendar

from PySide6.QtCore import QDateTime, QLocale, QObject, Property, QTimer, Qt, Signal, Slot

from desktop_preferences import DesktopVisibilityPreference


def month_view(today, locale, offset=0):
    date = today.addMonths(offset)
    first = locale.firstDayOfWeek().value - 1
    columns = [(first + index) % 7 + 1 for index in range(7)]
    weeks = Calendar(first).monthdayscalendar(date.year(), date.month())
    days = [day for week in weeks for day in week]
    working = {day.value for day in locale.weekdays()}
    days.extend([0] * (42 - len(days)))
    month = locale.standaloneMonthName(date.month(), QLocale.LongFormat)
    year = locale.toString(date, 'yyyy')
    if locale.language() in (QLocale.Chinese, QLocale.Cantonese, QLocale.Japanese):
        heading = locale.toString(date, 'yyyy年M月')
    elif locale.language() == QLocale.Korean:
        heading = locale.toString(date, 'yyyy년 M월')
    else:
        heading = f'{month} {year}'
    return dict(month=month, year=year, heading=heading, day=today.day() if not offset else -1,
                today=locale.toString(today, QLocale.LongFormat),
                iso=today.toString('yyyy-MM-dd'), days=days, weeks=len(weeks),
                weekdays=[locale.standaloneDayName(day, QLocale.ShortFormat) for day in columns],
                restColumns=[day not in working for day in columns],
                initials=[locale.standaloneDayName(day, QLocale.NarrowFormat) for day in columns],
                dayLabels=[locale.toString(day) if day else '' for day in days])


class DesktopCalendar(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.preference = DesktopVisibilityPreference(self, 'calendar', editable=True)
        self.preference.changed.connect(self.refresh)
        self.view = {}
        self.clock = QTimer(self, singleShot=True)
        self.clock.setTimerType(Qt.PreciseTimer)
        self.clock.timeout.connect(self.refresh)
        self.refresh()

    @Property(bool, notify=changed)
    def shown(self):
        return bool(self.view)

    @Property('QVariantMap', notify=changed)
    def page(self):
        return self.view

    @Slot(QDateTime, int, result='QVariantMap')
    def panelMonth(self, instant, offset):
        # The menu clock stays available with the desktop widget turned off.
        return month_view(instant.date(), QLocale.system(), offset)

    def refresh(self):
        view = {}
        if self.preference.shown:
            now = QDateTime.currentDateTime()
            view = month_view(now.date(), QLocale.system())
            time = now.time()
            self.clock.start((60 - time.second()) * 1000 - time.msec())
        else:
            self.clock.stop()
        if view != self.view:
            self.view = view
            self.changed.emit()
