import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Screen Text")
    width: 570
    height: 355
    minimumWidth: 280
    minimumHeight: 132
    readonly property bool compact: width < 380 || height < 250
    visible: !reader.hiddenForCapture
    color: "transparent"
    font: theme.uiFont
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar { targetWindow: root; appearance: theme; canFullscreen: false }
    onClosing: reader.clear()

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.compact ? 6 : theme.tokens.space.page
        spacing: root.compact ? 4 : theme.tokens.space.section

        RowLayout {
            Layout.fillWidth: true
            spacing: root.compact ? 4 : 5
            component ActionButton: Button {
                Layout.preferredWidth: root.compact ? contentItem.implicitWidth + leftPadding + rightPadding : implicitWidth
                Layout.preferredHeight: root.compact ? 30 : implicitHeight
                horizontalPadding: root.compact ? 8 : padding + 2
            }
            ActionButton {
                text: qsTr("Read Screen…")
                enabled: !reader.waiting
                onClicked: reader.readScreen()
            }
            ActionButton {
                text: qsTr("Read Window…")
                enabled: !reader.waiting
                onClicked: reader.readWindow()
            }
            ActionButton {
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
            contentWidth: availableWidth
            clip: true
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
