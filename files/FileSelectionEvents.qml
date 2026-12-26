import QtQuick

Timer {
    required property var fileBrowser
    required property Item view
    required property bool publishAllowed
    property var pending: []

    interval: 125
    onTriggered: {
        const events = pending
        pending = []
        if (!publishAllowed) return
        const items = events.filter(event => event.item && event.item.visible).map(event => event.item)
        fileBrowser.notify_accessible_selection(view, items)
    }

    function queue(item, selected) {
        const existing = pending.findIndex(event => event.item === item)
        if (existing === -1) pending.push({item, selected})
        else if (pending[existing].selected !== selected) pending.splice(existing, 1)
        restart()
    }

    function retire(item) {
        // The same delegate can represent another file before this timer fires.
        if (!pending.length) return
        const existing = pending.findIndex(event => event.item === item)
        if (existing !== -1) pending.splice(existing, 1)
    }
}
