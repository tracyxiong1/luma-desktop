import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    readonly property bool choosingDisplay: captureMode === "screen-share" && displayChoices.length > 1
    visible: true
    width: 442
    height: choosingDisplay ? 253 : 205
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
    Shortcut { sequence: "Escape"; onActivated: review.finish(false, 0) }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 20
        spacing: 8

        Label {
            Layout.fillWidth: true
            text: forTextRecognition ? qsTr("Read text from the desktop?")
                 : root.choosingDisplay ? qsTr("Which display would you like to share?")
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
        ComboBox {
            id: displayChoice
            Layout.fillWidth: true
            visible: root.choosingDisplay
            enabled: visible
            Accessible.name: qsTr("Display to share")
            model: displayChoices.map(function(size, index) {
                return (index === 0 ? qsTr("Left display · %1 × %2") : qsTr("Right display · %1 × %2"))
                    .arg(size[0]).arg(size[1])
            })
        }
        Item { Layout.fillHeight: true }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            spacing: 8
            ConsentButton { id: cancelButton; label: qsTr("Cancel"); onActivated: review.finish(false, 0) }
            ConsentButton {
                label: captureMode === "screen-share" ? qsTr("Share Display")
                     : captureMode === "color" ? qsTr("Choose Color")
                     : captureMode === "region" ? qsTr("Select Region") : qsTr("Allow Once")
                primary: true
                onActivated: review.finish(true, root.choosingDisplay ? displayChoice.currentIndex : 0)
            }
        }
    }
}
