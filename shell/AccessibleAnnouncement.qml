import QtQuick

Item {
    id: notice
    required property var bridge
    required property bool sourceVisible
    required property string announcement
    property int legacyDelay: 0
    visible: false
    property bool standardAnnouncement: false
    Accessible.role: standardAnnouncement ? Accessible.StaticText : Accessible.Notification
    Accessible.name: announcement
    Accessible.focusable: false
    onAnnouncementChanged: queue()
    onSourceVisibleChanged: queue()

    function queue() {
        visible = false
        legacyTimer.stop()
        if (!sourceVisible || !announcement.length) return
        if (legacyDelay && !bridge.hasAnnouncementListener()) legacyTimer.start()
        else Qt.callLater(publish)
    }

    function publish() {
        if (!sourceVisible || !announcement.length || visible) return
        standardAnnouncement = bridge.hasAnnouncementListener()
        visible = true
        if (standardAnnouncement)
            Accessible.announce(announcement, Accessible.Polite)
    }

    Timer {
        id: legacyTimer
        interval: notice.legacyDelay
        onTriggered: notice.publish()
    }
}
