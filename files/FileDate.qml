import QtQuick

// Share the local calendar boundary across all visible rows. Recompute
// labels only when the date or time zone changes, including after resume.
Timer {
    property date reference: new Date()
    property var region: Qt.locale()
    readonly property string today: reference.toDateString()
    readonly property string yesterday: new Date(reference.getFullYear(), reference.getMonth(),
                                                reference.getDate() - 1, 12).toDateString()
    interval: 15000
    repeat: true
    triggeredOnStart: true
    onTriggered: {
        const now = new Date()
        if (now.toDateString() !== today || now.getTimezoneOffset() !== reference.getTimezoneOffset())
            reference = now
    }

    function compactLabel(milliseconds, fallback) {
        if (milliseconds == null) return fallback
        const date = new Date(milliseconds)
        const day = date.toDateString()
        if (day === today) return qsTranslate("Files", "Today")
        if (day === yesterday) return qsTranslate("Files", "Yesterday")
        return region.name === "C" ? date.toLocaleDateString(region, "yyyy-MM-dd")
                                   : date.toLocaleDateString(region, Locale.ShortFormat)
    }

    function label(milliseconds, fallback) {
        if (milliseconds == null) return fallback
        const date = new Date(milliseconds)
        const day = date.toDateString()
        const time = date.toLocaleTimeString(region, Locale.ShortFormat)
        if (day === today) return qsTranslate("Files", "Today, %1").arg(time)
        if (day === yesterday) return qsTranslate("Files", "Yesterday, %1").arg(time)
        return region.name === "C" ? fallback : date.toLocaleDateString(region, Locale.ShortFormat) + " " + time
    }
}
