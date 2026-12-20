import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: page
    required property var settingsWindow
    readonly property alias toggleControl: readerToggle
    readonly property var focusControls: [readerToggle]
    readonly property var state: screenReaderSettings.model
    contentWidth: availableWidth
    clip: true
    onVisibleChanged: screenReaderSettings.activate(visible)

    function diagnostics() {
        return {toggle: settingsWindow.box(readerToggle), status: state.status,
            checked: readerToggle.checked, message: readerStatus.text}
    }

    ColumnLayout {
        width: page.availableWidth
        spacing: theme.tokens.space.panel
        Label {
            text: qsTr("Accessibility")
            visible: settingsWindow.compactNavigation
            font.pixelSize: theme.tokens.font.page
            font.bold: true
            Accessible.role: Accessible.Heading
            Layout.topMargin: theme.tokens.space.xs
            Layout.leftMargin: theme.tokens.space.page
        }
        Pane {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            background: Rectangle {
                color: theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
                radius: theme.tokens.radius.large
            }
            ColumnLayout {
                width: parent.width
                spacing: theme.tokens.space.md
                CheckBox {
                    id: readerToggle
                    text: qsTr("Screen Reader")
                    checked: page.state.status === "running" || page.state.status === "stopping"
                    enabled: page.state.status.length > 0
                    nextCheckState: function() {
                        screenReaderSettings.toggle(page.settingsWindow)
                        return checkState
                    }
                    Accessible.description: readerStatus.text
                    Accessible.onPressAction: screenReaderSettings.toggle(page.settingsWindow)
                }
                Label {
                    id: readerStatus
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: page.state.error ? qsTr("Could not change the screen reader. Try again.")
                        : page.state.status === "starting" ? qsTr("Starting the screen reader…")
                        : page.state.status === "stopping" ? qsTr("Stopping the screen reader…")
                        : page.state.status === "failed" ? qsTr("The screen reader stopped. Turn it on to try again.")
                        : qsTr("Read the focused controls and text aloud.")
                    Accessible.role: page.state.error || page.state.status === "failed"
                        ? Accessible.AlertMessage : Accessible.StaticText
                }
            }
        }
    }
}
