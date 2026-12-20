import QtQuick

// One clock for the whole sheet. Hidden history needs no periodic updates.
Timer {
    property date instant: new Date()
    property var region: Qt.locale()
    interval: 15000
    repeat: true
    triggeredOnStart: true
    onTriggered: instant = new Date()

    function label(received) {
        const age = instant.getTime() - received.getTime()
        // A notification may arrive between ticks. Treat only that small
        // forward offset as recent when the system clock moves backwards.
        if (age >= -interval && age < 60000) return qsTr("now")
        if (age >= 60000 && age < 3600000)
            return qsTr("%1m ago").arg(Math.floor(age / 60000))
        if (received.toDateString() === instant.toDateString())
            return received.toLocaleTimeString(region, Locale.ShortFormat)
        const yesterday = new Date(instant.getTime())
        yesterday.setDate(yesterday.getDate() - 1)
        if (received.toDateString() === yesterday.toDateString()) return qsTr("Yesterday")
        return received.toLocaleDateString(region, Locale.ShortFormat)
    }
}
