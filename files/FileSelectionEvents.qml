import QtQuick

Timer {
    required property var browser
    required property Item view
    required property bool publishAllowed
    property var pending: []

    interval: 125
    onTriggered: {
        const events = pending
        pending = []
        if (!publishAllowed) return
        const rows = events.filter(event => event.item && event.item.visible).map(event => event.item)
        browser.notify_accessible_selection(view, rows)
    }

    function queue(item, selected) {
        const existing = pending.findIndex(event => event.item === item)
        if (existing === -1) pending.push({item, selected})
        else if (pending[existing].selected !== selected) pending.splice(existing, 1)
        restart()
    }
}
