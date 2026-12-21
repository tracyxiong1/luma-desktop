import QtQuick

Timer {
    required property bool compact
    property var region: Qt.locale()
    property date instant: new Date()
    readonly property int weekIndex: (instant.getDay() + 7 - region.firstDayOfWeek) % 7
    function weekDay(index: int): date {
        // Calendar arithmetic at local noon also works for 23- and 25-hour days.
        return new Date(instant.getFullYear(), instant.getMonth(), instant.getDate() + index - weekIndex, 12)
    }
    readonly property string fullDate: instant.toLocaleDateString(region, Locale.LongFormat)
    property int dateTimeBudget: 0
    readonly property TextMetrics dateMeasure: TextMetrics {
        font: displayFont
        text: compact ? "" : calendarDate(instant, region) + "  "
    }
    readonly property bool showDate: !compact && (dateTimeBudget <= 0 || datedWidth <= dateTimeBudget)
    readonly property string datePrefix: showDate ? dateMeasure.text : ""
    // Narrow panels drop the date first. Only force a numeric clock if
    // the localized time would push a menu target out of the status strip.
    property int compactBudget: 0
    readonly property bool numericOnly: !showDate && timeWidth > (compact ? compactBudget : dateTimeBudget)
    readonly property string timeText: numericOnly ? Qt.formatTime(instant, "HH:mm")
        : instant.toLocaleTimeString(region, Locale.ShortFormat)
    readonly property string text: datePrefix + timeText

    // Keep adjacent status targets stationary through 9:59 → 10:00 and noon.
    // Measure both localized day periods with the same font as the visible clock.
    property font displayFont
    // TextMetrics notifies bindings when the panel changes font without a date change.
    function sample(hour: int): string {
        return new Date(2026, 0, 1, hour, 0).toLocaleTimeString(region, Locale.ShortFormat)
    }
    readonly property TextMetrics morning: TextMetrics { font: displayFont; text: sample(10) }
    readonly property TextMetrics evening: TextMetrics { font: displayFont; text: sample(22) }
    readonly property TextMetrics numeric: TextMetrics { font: displayFont; text: "00:00" }
    readonly property int reservedWidth: numericOnly ? Math.ceil(numeric.advanceWidth) + 1 : localizedWidth
    readonly property real widestTime: Math.max(morning.advanceWidth, evening.advanceWidth)
    readonly property int timeWidth: Math.ceil(widestTime) + 1
    readonly property int datedWidth: Math.ceil(dateMeasure.advanceWidth + widestTime) + 1
    readonly property int localizedWidth: showDate ? datedWidth : timeWidth

    function calendarDate(now, locale) {
        const language = locale.name.split("_")[0]
        let pattern
        if (language === "zh" || language === "ja")
            pattern = "M月d日 ddd"
        else if (language === "ko")
            pattern = "M월 d일 ddd"
        else {
            const order = locale.dateFormat(Locale.ShortFormat)
            pattern = locale.name !== "C" && order.indexOf("d") < order.indexOf("M")
                ? "ddd d MMM" : "ddd MMM d"
        }
        return now.toLocaleDateString(locale, pattern)
    }

    repeat: true
    interval: 1000
    triggeredOnStart: true
    onTriggered: {
        const now = new Date()
        if (Math.floor(now.getTime() / 60000) !== Math.floor(instant.getTime() / 60000)
                || now.getTimezoneOffset() !== instant.getTimezoneOffset())
            instant = now
    }
}
