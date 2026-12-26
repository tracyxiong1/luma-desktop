import QtQuick

Item {
    id: notice
    required property var bridge
    required property bool sourceVisible
    required property string announcement
    property int legacyDelay: 0
    visible: false
    property bool standardAnnouncement: false

    // A reader may cache the role at first discovery. Give each delivery
    // mode its own stable identity so a polite label never doubles as a
    // legacy notification when it becomes visible.
    Item {
        id: standard
        anchors.fill: parent
        visible: notice.standardAnnouncement
        Accessible.role: Accessible.StaticText
        Accessible.name: notice.standardAnnouncement ? notice.announcement : ""
        Accessible.focusable: false
    }
    Item {
        anchors.fill: parent
        visible: !notice.standardAnnouncement
        Accessible.role: Accessible.Notification
        Accessible.name: notice.standardAnnouncement ? "" : notice.announcement
        Accessible.focusable: false
    }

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
            standard.Accessible.announce(announcement, Accessible.Polite)
    }

    Timer {
        id: legacyTimer
        interval: notice.legacyDelay
        onTriggered: notice.publish()
    }
}
