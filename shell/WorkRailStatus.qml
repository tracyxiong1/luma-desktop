import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: status
    required property var model
    palette: Luma.ControlPalette { appearance: theme }
    title: "Luma Work Rail Status"
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
    visible: model.active === true
    color: theme.tokens.colors.transparent
    width: 360
    height: 54

    readonly property var selection: model.selection || null
    readonly property string groupName: {
        if (!selection) return qsTr("Group unavailable")
        let names = selection.names.map(name => name || qsTr("Untitled window")).join(", ")
        if (selection.more > 0) names += qsTr(" and %1 more").arg(selection.more)
        return names
    }
    readonly property string positionText: selection
        ? qsTr("%1 of %2").arg(selection.position).arg(selection.total) : ""
    readonly property string announcement: [qsTr("Application groups"), groupName, positionText]
        .filter(part => part.length).join(". ")
    property bool presented: false
    property bool announcementVisible: false
    property string publishedAnnouncement: ""

    function publishAnnouncement() {
        if (!visible || !presented) return
        publishedAnnouncement = announcement
        announcementVisible = true
    }
    function refreshAnnouncement() {
        if (!presented || publishedAnnouncement === announcement) return
        // Orca also handles the notification's showing-state change on AT-SPI.
        announcementVisible = false
        Qt.callLater(publishAnnouncement)
    }
    onAnnouncementChanged: refreshAnnouncement()
    onVisibleChanged: if (!visible) {
        presented = false
        announcementVisible = false
        publishedAnnouncement = ""
    }
    onFrameSwapped: if (visible && !presented) {
        presented = true
        refreshAnnouncement()
    }

    Rectangle {
        anchors.fill: parent
        radius: theme.tokens.radius.panel
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
        ColumnLayout {
            anchors.fill: parent
            anchors.leftMargin: theme.tokens.space.lg
            anchors.rightMargin: theme.tokens.space.lg
            anchors.topMargin: theme.tokens.space.xs
            anchors.bottomMargin: theme.tokens.space.xs
            spacing: 0
            Label {
                Layout.fillWidth: true
                text: status.positionText.length
                    ? qsTr("Application groups · %1").arg(status.positionText) : qsTr("Application groups")
                textFormat: Text.PlainText
                color: theme.tokens.colors.muted
                font.pixelSize: theme.tokens.font.caption
                Accessible.ignored: true
            }
            Label {
                Layout.fillWidth: true
                visible: status.announcementVisible
                text: status.groupName
                textFormat: Text.PlainText
                color: theme.tokens.colors.text
                font.pixelSize: theme.tokens.font.subtitle
                elide: Text.ElideRight
                Accessible.name: status.publishedAnnouncement
                Accessible.role: Accessible.Notification
                Accessible.focusable: false
            }
        }
    }
}
