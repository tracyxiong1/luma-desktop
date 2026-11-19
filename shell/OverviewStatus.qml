import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window

Window {
    id: status
    required property var model
    title: "Luma Overview"
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    visible: !!model.scope
    width: 560
    height: 62
    color: theme.tokens.colors.transparent

    readonly property var selection: model.selection || null
    readonly property string scopeName: model.scope === "application" ? qsTr("Application overview")
        : qsTr("Window overview")
    readonly property string windowName: selection ? selection.name || qsTr("Untitled window")
        : qsTr("No windows in this workspace")
    readonly property string positionText: selection ? qsTr("%1 of %2").arg(selection.position).arg(model.windows) : ""
    readonly property string displayText: selection && model.displays > 1
        ? qsTr("Display %1").arg(selection.display) : ""
    readonly property string details: selection ? [positionText, displayText,
                     selection.minimized ? qsTr("Minimized") : ""].filter(part => part.length).join(" · ") : ""
    readonly property string announcement: [scopeName, windowName, positionText, displayText,
                    selection && selection.minimized ? qsTr("Minimized") : ""].filter(part => part.length).join(". ")
    property bool presented: false
    property bool notificationVisible: false
    property string publishedName: ""
    property string publishedAnnouncement: ""

    function publishNotification() {
        if (!visible || !presented) return
        publishedName = windowName
        publishedAnnouncement = announcement
        notificationVisible = true
    }
    function refreshNotification() {
        if (!presented || publishedAnnouncement === announcement) return
        // Publish a real showing-state change with the complete text. Older
        // Orca versions consume notification visibility events.
        notificationVisible = false
        Qt.callLater(publishNotification)
    }
    onAnnouncementChanged: refreshNotification()
    onVisibleChanged: if (!visible) {
        presented = false
        notificationVisible = false
        publishedAnnouncement = ""
    }
    onFrameSwapped: {
        if (visible && !presented) {
            presented = true
            refreshNotification()
        }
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
                text: status.details ? status.scopeName + " · " + status.details : status.scopeName
                textFormat: Text.PlainText
                color: theme.tokens.colors.muted
                font.pixelSize: theme.tokens.font.caption
                elide: Text.ElideRight
                Accessible.ignored: true
            }
            Label {
                Layout.fillWidth: true
                visible: status.notificationVisible
                text: status.publishedName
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
