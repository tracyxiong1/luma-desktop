import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    visible: true
    width: 442
    height: 205
    minimumWidth: width
    minimumHeight: height
    maximumWidth: width
    maximumHeight: height
    title: pickColorRequest ? qsTr("Color Request") : qsTr("Screenshot Request")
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
    Shortcut { sequence: "Escape"; onActivated: review.finish(false) }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 20
        spacing: 8

        Label {
            Layout.fillWidth: true
            text: pickColorRequest ? qsTr("Choose a color from the desktop?")
                                   : qsTr("Share a screenshot of the desktop?")
            font.pixelSize: 17
            font.weight: Font.DemiBold
            color: theme.tokens.colors.text
        }
        Label {
            Layout.fillWidth: true
            text: pickColorRequest ? qsTr("Choose one pixel from a snapshot of the current desktop.")
                                   : qsTr("One image of all displays will be sent to the requesting application.")
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        Label {
            Layout.fillWidth: true
            visible: requestingApplication !== ""
            text: qsTr("Requested by %1").arg(requestingApplication)
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: theme.tokens.colors.muted
        }
        Item { Layout.fillHeight: true }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            spacing: 8
            ConsentButton { id: cancelButton; label: qsTr("Cancel"); onActivated: review.finish(false) }
            ConsentButton { label: pickColorRequest ? qsTr("Choose Color") : qsTr("Allow Once"); primary: true; onActivated: review.finish(true) }
        }
    }
}
