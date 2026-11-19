import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window

Window {
    id: bannerWindow
    required property var bridge
    required property var controller
    required property bool centerOpen
    readonly property var notice: controller.banner
    readonly property string ticket: notice.ticket || ""
    property string presentedTicket: ""
    title: "Luma Notification"
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    visible: bridge.ready && !!ticket && !centerOpen
    width: 380
    height: 156
    color: theme.tokens.colors.transparent
    onFrameSwapped: {
        if (visible && presentedTicket !== ticket) {
            presentedTicket = ticket
            controller.presented(ticket)
        }
    }

    component NotificationAction: Button {
        property string key: ""
        property bool dismiss: false
        property string original: ""
        focusPolicy: Qt.NoFocus
        Accessible.pressed: original.length > 0
        onPressed: {
            original = bannerWindow.bridge.captureInput() && bannerWindow.presentedTicket === bannerWindow.ticket
                ? bannerWindow.ticket : ""
        }
        onCanceled: original = ""
        onClicked: {
            const ticket = original
            original = ""
            if (ticket.length) bannerWindow.controller.invoke(ticket, key, dismiss, false)
        }
        Accessible.onPressAction: bannerWindow.controller.invoke(bannerWindow.ticket, key, dismiss, true)
        contentItem: Label {
            text: parent.text
            textFormat: Text.PlainText
            color: theme.tokens.colors.text
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    Rectangle {
        anchors.fill: parent
        radius: theme.tokens.radius.panel
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
        ColumnLayout {
            anchors.fill: parent
            anchors.margins: theme.tokens.space.lg
            spacing: theme.tokens.space.xs
            RowLayout {
                Layout.fillWidth: true
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    spacing: 2
                    Label {
                        Layout.fillWidth: true
                        text: bannerWindow.notice.application || ""
                        visible: text.length > 0
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: theme.tokens.colors.muted
                        font.pixelSize: theme.tokens.font.caption
                    }
                    Label {
                        Layout.fillWidth: true
                        text: bannerWindow.notice.title || ""
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: theme.tokens.colors.text
                        font.pixelSize: theme.tokens.font.subtitle
                        font.bold: true
                    }
                }
                NotificationAction {
                    text: "×"
                    dismiss: true
                    Accessible.name: qsTr("Dismiss notification")
                    Layout.preferredWidth: 32
                    Layout.preferredHeight: 32
                }
            }
            Label {
                Layout.fillWidth: true
                Layout.fillHeight: true
                text: bannerWindow.notice.body || ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                elide: Text.ElideRight
                color: theme.tokens.colors.text
                font.pixelSize: theme.tokens.font.body
                Accessible.role: Accessible.Notification
            }
            RowLayout {
                Layout.fillWidth: true
                visible: actions.count > 0
                Repeater {
                    id: actions
                    model: bannerWindow.notice.actions || []
                    NotificationAction {
                        required property var modelData
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        Layout.preferredWidth: 100
                        Layout.preferredHeight: 30
                        text: modelData.label || qsTr("Open")
                        key: modelData.key
                    }
                }
            }
        }
    }
}
