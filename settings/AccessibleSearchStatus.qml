import QtQuick

Item {
    required property bool active
    property string message: ""
    property bool standardAnnouncement: false
    visible: false
    Accessible.role: standardAnnouncement ? Accessible.StaticText : Accessible.Notification
    Accessible.focusable: false
    Accessible.name: message
    onActiveChanged: if (!active) reset()

    function reset() {
        visible = false
        message = ""
    }

    function announce(text) {
        visible = false
        message = text
        // Set the name before the accessibility bridge reports the item as showing.
        Qt.callLater(show)
    }

    function show() {
        if (!active || !message.length) return
        standardAnnouncement = displays.hasAnnouncementListener()
        visible = true
        if (standardAnnouncement) Accessible.announce(message, Accessible.Polite)
    }
}
