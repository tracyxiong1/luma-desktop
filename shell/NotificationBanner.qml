import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: bannerWindow
    palette: Luma.ControlPalette { appearance: theme }
    required property var bridge
    required property var controller
    required property bool centerOpen
    readonly property var notice: controller.banner
    readonly property string ticket: notice.ticket || ""
    readonly property string criticalLabel: notice.critical === true ? qsTr("Critical") : ""
    property string presentedTicket: ""
    property string announcedTicket: ""
    property string announcement: ""
    title: "Luma Notification"
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    visible: bridge.ready && !!ticket && !centerOpen
    width: Math.max(1, Math.min(380, bridge.outputWidth - 32))
    height: Math.min(156, Math.max(76, Math.ceil(stack.implicitHeight) + 24))
    color: theme.tokens.colors.transparent
    function publishAnnouncement() {
        if (!visible || ticket !== presentedTicket || ticket === announcedTicket) return
        const parts = [criticalLabel, notice.application, notice.title, notice.body].filter(part => part && part.trim().length)
        announcement = parts.length ? parts.join(". ") : qsTr("Notification")
        announcedTicket = ticket
        spokenNotice.visible = true
    }
    onVisibleChanged: if (!visible) spokenNotice.visible = false
    onFrameSwapped: {
        if (visible && presentedTicket !== ticket) {
            presentedTicket = ticket
            controller.presented(ticket)
            // Orca versions that consume showing events need the final name
            // before this non-focusable notification becomes visible.
            spokenNotice.visible = false
            Qt.callLater(publishAnnouncement)
        }
    }

    Item {
        id: spokenNotice
        anchors.fill: parent
        visible: false
        Accessible.role: Accessible.Notification
        Accessible.focusable: false
        Accessible.name: bannerWindow.announcement
    }

    component NotificationAction: Button {
        id: actionButton
        hoverEnabled: true
        background: Rectangle {
            radius: height / 2
            color: actionButton.down || actionButton.hovered ? theme.tokens.colors.selection
                : actionButton.dismiss ? theme.tokens.colors.sidebar : theme.tokens.colors.surface
            border.width: theme.highContrast ? 1 : 0
            border.color: theme.tokens.colors.border
        }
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
            text: actionButton.text
            font.pixelSize: actionButton.dismiss ? 18 : theme.tokens.font.body
            textFormat: Text.PlainText
            color: theme.tokens.colors.text
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    Rectangle {
        anchors.fill: parent
        radius: 18
        color: theme.tokens.colors.panel
        border.color: theme.highContrast ? theme.tokens.colors.border : "#380c1a30"
        Rectangle {
            anchors.fill: parent
            anchors.margins: 1
            radius: parent.radius - 1
            visible: !theme.highContrast
            color: "transparent"
            border.color: theme.scheme === "dark" ? "#33ffffff" : "#b0ffffff"
        }
        ColumnLayout {
            id: stack
            anchors.fill: parent
            anchors.margins: 12
            spacing: theme.tokens.space.xs
            RowLayout {
                Layout.fillWidth: true
                spacing: 10
                Rectangle {
                    Layout.preferredWidth: 38
                    Layout.preferredHeight: 38
                    radius: 11
                    id: badge
                    readonly property color base: bannerWindow.notice.critical === true
                        ? theme.tokens.colors.errorStrong : theme.tokens.colors.accent
                    color: base
                    gradient: Gradient {
                        GradientStop { position: 0; color: theme.highContrast ? badge.base : Qt.lighter(badge.base, 1.13) }
                        GradientStop { position: 1; color: badge.base }
                    }
                    PanelSymbol {
                        anchors.centerIn: parent
                        glyph: "notifications"
                        scale: 0.64
                        ink: theme.tokens.colors.onAccent
                    }
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    spacing: 2
                    RowLayout {
                        Layout.fillWidth: true
                        visible: bannerWindow.criticalLabel.length > 0 || !!bannerWindow.notice.application
                        spacing: theme.tokens.space.xs
                        Label {
                            text: bannerWindow.criticalLabel
                            visible: text.length > 0
                            color: theme.tokens.colors.errorStrong
                            font.pixelSize: theme.tokens.font.caption
                            font.bold: true
                            Accessible.ignored: true
                        }
                        Label {
                            Layout.fillWidth: true
                            text: bannerWindow.notice.application || ""
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            color: theme.tokens.colors.muted
                            font.pixelSize: theme.tokens.font.caption
                        }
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
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    padding: 0
                }
            }
            Label {
                Layout.fillWidth: true
                Layout.leftMargin: 48
                Layout.minimumWidth: 0
                Layout.fillHeight: true
                Layout.minimumHeight: 0
                maximumLineCount: actions.count ? 3 : 5
                visible: text.length > 0
                text: bannerWindow.notice.body || ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                elide: Text.ElideRight
                color: theme.tokens.colors.text
                font.pixelSize: theme.tokens.font.body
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
