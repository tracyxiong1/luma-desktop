import QtQuick

Timer {
    required property bool compact
    property var region: Qt.locale()
    property date instant: new Date()
    readonly property string fullDate: instant.toLocaleDateString(region, Locale.LongFormat)
    readonly property string text: format(instant, region, compact)

    function format(now, locale, shortWidth) {
        // Keep the corner target stable when there is only room for five digits.
        if (shortWidth) return Qt.formatTime(now, "HH:mm")
        const time = now.toLocaleTimeString(locale, Locale.ShortFormat)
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
        return now.toLocaleDateString(locale, pattern) + "  " + time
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
