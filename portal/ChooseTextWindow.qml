import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Choose a Window")
    width: 550
    height: 375
    minimumWidth: 390
    minimumHeight: 290
    visible: true
    font: theme.uiFont
    color: "transparent"
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        canMinimize: false
        canFullscreen: false
    }

    Component.onCompleted: cancelButton.forceActiveFocus()
    Shortcut { sequence: "Escape"; onActivated: windowReview.finish(-1) }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 8

        Label {
            Layout.fillWidth: true
            text: qsTr("Select a window to preview before reading its text.")
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        ScrollView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            ListView {
                id: windows
                activeFocusOnTab: true
                Accessible.name: qsTr("Available windows")
                currentIndex: -1
                model: windowChoices
                delegate: ItemDelegate {
                    id: row
                    required property int index
                    required property var modelData
                    width: ListView.view.width
                    highlighted: ListView.isCurrentItem
                    Accessible.name: modelData.title + " · " + modelData.application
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
            visible: windows.count === 0
            text: qsTr("No windows are available in this workspace.")
        }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            ConsentButton { id: cancelButton; label: qsTr("Cancel"); onActivated: windowReview.finish(-1) }
            ConsentButton {
                label: qsTr("Preview Window")
                enabled: windows.currentIndex >= 0
                primary: true
                opacity: enabled ? 1 : 0.5
                onActivated: windowReview.finish(windows.currentIndex)
            }
        }
    }
}
