import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    readonly property var workArea: (screen && outputs.workAreas[screen.name]) || outputs.workArea
    readonly property bool shortWindow: height < 260
    width: Math.min(460, workArea.width || 460)
    height: Math.min(350, workArea.height || 350)
    minimumWidth: 240
    minimumHeight: 120
    title: localFile ? qsTr("Open File With") : qsTr("Open Link With")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        canMinimize: false
        canFullscreen: false
    }

    Component.onCompleted: cancelButton.forceActiveFocus()
    Shortcut { sequence: "Escape"; onActivated: review.finish(-1) }

    GridLayout {
        id: body
        anchors.fill: parent
        anchors.margins: root.shortWindow ? 6 : 20
        columns: root.shortWindow ? 2 : 1
        columnSpacing: 8
        rowSpacing: root.shortWindow ? 4 : 8
        ColumnLayout {
            Layout.row: 0
            Layout.column: 0
            Layout.fillWidth: true
            Layout.fillHeight: root.shortWindow
            Layout.preferredWidth: root.shortWindow ? body.width / 2 : -1
            spacing: root.shortWindow ? 2 : 8
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: root.shortWindow
                Layout.preferredHeight: 58
                contentWidth: availableWidth
                clip: true
                TextArea {
                    text: targetUri
                    readOnly: true
                    textFormat: TextEdit.PlainText
                    wrapMode: TextEdit.WrapAnywhere
                    Accessible.name: localFile ? qsTr("File location") : qsTr("Link address")
                }
            }
            Label {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                text: qsTr("Requested by %1").arg(requestingApplication)
                visible: requestingApplication !== ""
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: theme.tokens.colors.muted
            }
        }
        ListView {
            id: choices
            Layout.row: root.shortWindow ? 0 : 1
            Layout.column: root.shortWindow ? 1 : 0
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.preferredWidth: root.shortWindow ? body.width / 2 : -1
            clip: true
            model: applications
            currentIndex: initialChoice
            focus: true
            activeFocusOnTab: true
            keyNavigationEnabled: true
            Accessible.role: Accessible.List
            Accessible.name: qsTr("Applications")
            onHeightChanged: Qt.callLater(keepSelectionVisible)
            function keepSelectionVisible() {
                if (currentIndex >= 0 && height > 0) {
                    forceLayout()
                    positionViewAtIndex(currentIndex, ListView.Contain)
                }
            }
            delegate: ItemDelegate {
                required property var modelData
                required property int index
                width: ListView.view.width
                verticalPadding: root.shortWindow ? 4 : padding
                text: modelData.name
                highlighted: choices.currentIndex === index
                onClicked: choices.currentIndex = index
                Accessible.selected: highlighted
                contentItem: Label {
                    text: parent.text
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: parent.highlighted && !parent.down ? parent.palette.highlightedText : parent.palette.text
                    Accessible.ignored: true
                }
            }
            ScrollBar.vertical: ScrollBar {}
        }
        RowLayout {
            Layout.row: root.shortWindow ? 1 : 2
            Layout.column: 0
            Layout.columnSpan: root.shortWindow ? 2 : 1
            Layout.alignment: Qt.AlignRight
            ConsentButton {
                id: cancelButton
                Layout.preferredHeight: root.shortWindow ? 30 : implicitHeight
                label: qsTr("Cancel")
                onActivated: review.finish(-1)
            }
            ConsentButton {
                Layout.preferredHeight: root.shortWindow ? 30 : implicitHeight
                label: qsTr("Open")
                primary: true
                enabled: choices.currentIndex >= 0
                onActivated: review.finish(choices.currentIndex)
            }
        }
    }
}
