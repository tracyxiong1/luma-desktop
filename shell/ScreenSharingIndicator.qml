import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: indicator
    required property var bridge
    readonly property string generation: bridge.screenSharingGeneration
    visible: generation.length > 0
    title: "Luma Screen Sharing"
    transientParent: null
    width: 260
    height: 40
    flags: Qt.FramelessWindowHint
    color: "transparent"
    palette: Luma.ControlPalette { appearance: theme }

    Rectangle {
        anchors.fill: parent
        radius: theme.tokens.radius.medium
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
    }

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: 12
        anchors.rightMargin: 6
        spacing: 8

        Rectangle {
            implicitWidth: 8
            implicitHeight: 8
            radius: 4
            color: theme.tokens.colors.errorStrong
        }
        Label {
            Layout.fillWidth: true
            text: indicator.bridge.screenSharingWindow ? qsTr("Sharing a window") : qsTr("Sharing your screen")
            color: theme.tokens.colors.text
            elide: Text.ElideRight
        }
        Button {
            id: stop
            text: qsTr("Stop sharing")
            Accessible.description: indicator.bridge.shortcutLabels.stop_sharing
            focus: true
            property string pressedGeneration: ""
            onPressed: pressedGeneration = indicator.generation
            onCanceled: pressedGeneration = ""
            onClicked: {
                indicator.bridge.stopScreenSharing(pressedGeneration)
                pressedGeneration = ""
            }
            Accessible.onPressAction: indicator.bridge.stopScreenSharing(indicator.generation)
        }
    }
}
