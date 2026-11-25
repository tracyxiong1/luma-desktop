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
    title: forTextRecognition ? qsTr("Screen Text Request")
         : captureMode === "screen-share" ? qsTr("Screen Sharing Request")
         : captureMode === "color" ? qsTr("Color Request") : qsTr("Screenshot Request")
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
            text: forTextRecognition ? qsTr("Read text from the desktop?")
                 : captureMode === "screen-share" ? qsTr("Share this display?")
                 : captureMode === "color" ? qsTr("Choose a color from the desktop?")
                 : captureMode === "region" ? qsTr("Choose what to share?")
                 : qsTr("Share a screenshot of the desktop?")
            font.pixelSize: 17
            font.weight: Font.DemiBold
            color: theme.tokens.colors.text
        }
        Label {
            Layout.fillWidth: true
            text: forTextRecognition ? qsTr("Only recognized text from your selection will go to the requesting app. No image is saved.")
                 : captureMode === "screen-share" ? qsTr("The requesting application can see your display until the share ends.")
                 : captureMode === "color" ? qsTr("Choose one pixel from a snapshot of the current desktop.")
                 : captureMode === "region" ? qsTr("Only the area you select will be sent to the requesting application.")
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
            ConsentButton {
                label: captureMode === "screen-share" ? qsTr("Share Display")
                     : captureMode === "color" ? qsTr("Choose Color")
                     : captureMode === "region" ? qsTr("Select Region") : qsTr("Allow Once")
                primary: true
                onActivated: review.finish(true)
            }
        }
    }
}
