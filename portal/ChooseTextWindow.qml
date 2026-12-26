import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Choose a Window")
    readonly property var workArea: (screen && outputs.workAreas[screen.name]) || outputs.workArea
    readonly property bool shortWindow: height < 240
    readonly property bool compact: width < 390 || shortWindow
    readonly property string prompt: qsTr("Select a window to preview before reading its text.")
    width: Math.min(550, workArea.width || 550)
    height: Math.min(375, workArea.height || 375)
    minimumWidth: 240
    minimumHeight: 132
    font: theme.uiFont
    color: "transparent"
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        caption: root.width < 390 ? qsTr("Pick Window") : root.title
        canMinimize: false
        canFullscreen: false
    }

    Component.onCompleted: cancelButton.forceActiveFocus()
    Shortcut { sequence: "Escape"; onActivated: windowReview.finish(-1) }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.compact ? 6 : 16
        spacing: root.compact ? 4 : 8

        Label {
            Layout.fillWidth: true
            visible: !root.shortWindow
            text: root.prompt
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        ScrollView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: windows.count > 0
            clip: true
            contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            ListView {
                id: windows
                activeFocusOnTab: true
                Accessible.name: qsTr("Available windows")
                Accessible.description: root.prompt
                currentIndex: -1
                model: windowChoices
                onHeightChanged: Qt.callLater(keepSelectionVisible)

                function keepSelectionVisible() {
                    if (currentIndex >= 0 && height > 0) {
                        forceLayout()
                        positionViewAtIndex(currentIndex, ListView.Contain)
                    }
                }
                delegate: ItemDelegate {
                    id: row
                    required property int index
                    required property var modelData
                    width: ListView.view.width
                    verticalPadding: root.compact ? 3 : padding
                    highlighted: ListView.isCurrentItem
                    Accessible.name: modelData.title + " · " + modelData.application
                    Accessible.selected: highlighted
                    contentItem: ColumnLayout {
                        spacing: 2
                        Label {
                            Layout.fillWidth: true
                            text: row.modelData.title
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            font.bold: true
                        }
                        Label {
                            Layout.fillWidth: true
                            text: row.modelData.application
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            color: theme.tokens.colors.muted
                        }
                    }
                    onClicked: {
                        windows.currentIndex = index
                        windows.forceActiveFocus(Qt.MouseFocusReason)
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: windows.count === 0
            text: qsTr("No windows are available in this workspace.")
            wrapMode: Text.WordWrap
        }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            ConsentButton {
                id: cancelButton
                Layout.preferredHeight: root.compact ? 30 : implicitHeight
                label: qsTr("Cancel")
                onActivated: windowReview.finish(-1)
            }
            ConsentButton {
                Layout.preferredHeight: root.compact ? 30 : implicitHeight
                label: qsTr("Preview Window")
                pointerChoice: windows.currentIndex
                enabled: windows.currentIndex >= 0
                primary: true
                opacity: enabled ? 1 : 0.5
                onActivated: windowReview.finish(windows.currentIndex)
            }
        }
    }
}
