import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property list<Item> focusControls: [reverse, retry]
    readonly property alias reverseControl: reverse
    readonly property var state: displays.model
    readonly property var preference: state.scrolling
    readonly property string failure: {
        if (state.scroll_error) return qsTr(state.scroll_error)
        if (preference.storage_unavailable || preference.storage?.status === "write_failed")
            return qsTr("Could not save the scrolling preference.")
        if (preference.read_failed) return qsTr("Could not read the saved scrolling preference.")
        return ""
    }
    clip: true
    contentWidth: availableWidth

    function diagnostics() {
        return {reverse: settingsWindow.box(reverse), checked: reverse.checked, status: statusLabel.text}
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.panel
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Mouse and Trackpad")
            visible: settingsWindow.compactNavigation
            font.pixelSize: theme.tokens.font.page
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Pane {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            padding: theme.tokens.space.section
            background: Rectangle {
                color: theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
                radius: theme.tokens.radius.large
            }
            ColumnLayout {
                width: parent.width
                spacing: theme.tokens.space.md
                CheckBox {
                    id: reverse
                    text: qsTr("Reverse scrolling")
                    Accessible.description: detail.text
                    enabled: root.state.ready && !root.state.scroll_pending
                        && typeof root.preference.reversed === "boolean"
                    checked: root.preference.reversed === true
                    nextCheckState: function() {
                        displays.setReverseScrolling(root.settingsWindow, !checked)
                        return checked ? Qt.Checked : Qt.Unchecked
                    }
                }
                Label {
                    id: detail
                    Layout.fillWidth: true
                    text: qsTr("Reverse horizontal and vertical scrolling in this desktop.")
                    color: theme.tokens.colors.muted
                    wrapMode: Text.WordWrap
                }
            }
        }
        Label {
            id: statusLabel
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            visible: text.length > 0
            text: root.failure || (root.preference.storage?.status === "saving"
                  ? qsTr("Saving scrolling preference…") : "")
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
            Item {
                anchors.fill: parent
                visible: false
                readonly property string message: root.visible && root.settingsWindow.active ? root.failure : ""
                Accessible.role: Accessible.Notification
                Accessible.name: message
                Accessible.focusable: false
                onMessageChanged: {
                    visible = false
                    // Publish the name before AT-SPI reports that the item is showing.
                    Qt.callLater(show)
                }
                function show() { visible = message.length > 0 }
            }
        }
        Button {
            id: retry
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Retry")
            Accessible.name: qsTr("Retry saving the scrolling preference")
            visible: root.preference.storage?.status === "write_failed"
            enabled: reverse.enabled
            onClicked: {
                reverse.forceActiveFocus(Qt.TabFocusReason)
                displays.setReverseScrolling(root.settingsWindow, reverse.checked)
            }
        }
    }
}
