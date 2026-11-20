import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    visible: true
    width: 460
    height: 350
    minimumWidth: 340
    minimumHeight: 260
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

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 20
        spacing: 8
        ScrollView {
            Layout.fillWidth: true
            Layout.preferredHeight: 58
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
            text: qsTr("Requested by %1").arg(requestingApplication)
            visible: requestingApplication !== ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: theme.tokens.colors.muted
        }
        ListView {
            id: choices
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            model: applications
            currentIndex: initialChoice
            focus: true
            activeFocusOnTab: true
            keyNavigationEnabled: true
            Accessible.role: Accessible.List
            Accessible.name: qsTr("Applications")
            delegate: ItemDelegate {
                required property var modelData
                required property int index
                width: ListView.view.width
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
            Layout.alignment: Qt.AlignRight
            ConsentButton { id: cancelButton; label: qsTr("Cancel"); onActivated: review.finish(-1) }
            ConsentButton {
                label: qsTr("Open")
                primary: true
                enabled: choices.currentIndex >= 0
                onActivated: review.finish(choices.currentIndex)
            }
        }
    }
}
