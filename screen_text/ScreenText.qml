import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Screen Text")
    width: 570
    height: 355
    minimumWidth: 360
    minimumHeight: 240
    visible: !reader.hiddenForCapture
    color: "transparent"
    font: theme.uiFont
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar { targetWindow: root; appearance: theme; canFullscreen: false }
    onClosing: reader.clear()

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: theme.tokens.space.page
        spacing: theme.tokens.space.section

        RowLayout {
            Layout.fillWidth: true
            Button {
                text: qsTr("Read Screen…")
                enabled: !reader.waiting
                onClicked: reader.readScreen()
            }
            Button {
                text: qsTr("Read Window…")
                enabled: !reader.waiting
                onClicked: reader.readWindow()
            }
            Button {
                text: qsTr("Clear")
                enabled: reader.text.length > 0
                onClicked: reader.clear()
            }
        }
        Label {
            Layout.fillWidth: true
            visible: reader.message.length > 0
            text: reader.message
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
            Accessible.role: Accessible.StaticText
        }
        ScrollView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            TextArea {
                text: reader.text
                textFormat: TextEdit.PlainText
                readOnly: true
                selectByMouse: true
                wrapMode: TextEdit.Wrap
                Accessible.name: qsTr("Recognized text")
            }
        }
    }
}
