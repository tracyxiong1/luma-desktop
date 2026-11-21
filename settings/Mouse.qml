import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property alias reverseControl: reverse
    readonly property var state: displays.model
    readonly property var preference: state.scrolling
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
            text: {
                if (root.state.scroll_error) return root.state.scroll_error
                if (root.preference.storage_unavailable || root.preference.storage?.status === "write_failed")
                    return qsTr("Could not save the scrolling preference.")
                if (root.preference.read_failed) return qsTr("Could not read the saved scrolling preference.")
                if (root.preference.storage?.status === "saving") return qsTr("Saving scrolling preference…")
                return ""
            }
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
    }
}
