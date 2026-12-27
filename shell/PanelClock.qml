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
    // Choose one format for the whole year. A wider day or month must not
    // push the status buttons sideways at midnight.
    readonly property bool showWeekday: !compact && (dateTimeBudget <= 0 || datedWidth <= dateTimeBudget)
    readonly property bool showDate: showWeekday || (!compact && shortDateWidth <= dateTimeBudget)
    readonly property string datePrefix: showDate
        ? instant.toLocaleDateString(region, datePattern(region, showWeekday)) + "  " : ""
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
    // Reserve the widest weekday and month once per locale/font. The panel
    // uses tabular digits. Days 10–16 cover every weekday with two digits.
    readonly property FontMetrics dateFont: FontMetrics { font: displayFont }
    function measureDate(withWeekday) {
        // advanceWidth() alone does not subscribe to font changes.
        if (dateFont.font.pixelSize <= 0 && dateFont.font.pointSize <= 0) return 0
        const pattern = datePattern(region, withWeekday) + "  "
        let width = 0
        for (let month = 0; month < 12; ++month) {
            for (let day = 10; day <= (withWeekday ? 16 : 10); ++day) {
                const sampleDate = new Date(2026, month, day, 12)
                width = Math.max(width, dateFont.advanceWidth(sampleDate.toLocaleDateString(region, pattern)))
            }
        }
        return Math.ceil(width) + timeWidth
    }
    // Resolve the clock face font before measuring all 84 weekday/month
    // combinations. Component completion is synchronous, before the first frame.
    property bool metricsReady: false
    Component.onCompleted: metricsReady = true
    readonly property int datedWidth: !metricsReady || compact ? 0 : measureDate(true)
    readonly property int shortDateWidth: !metricsReady || compact ? 0 : measureDate(false)
    readonly property int localizedWidth: showWeekday ? datedWidth : showDate ? shortDateWidth : timeWidth

    function datePattern(locale, withWeekday) {
        const language = locale.name.split("_")[0]
        let pattern
        if (language === "zh" || language === "ja")
            pattern = "M月d日"
        else if (language === "ko")
            pattern = "M월 d일"
        else {
            const order = locale.dateFormat(Locale.ShortFormat)
            pattern = locale.name !== "C" && order.indexOf("d") < order.indexOf("M")
                ? "d MMM" : "MMM d"
            return withWeekday ? "ddd " + pattern : pattern
        }
        return withWeekday ? pattern + " ddd" : pattern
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
