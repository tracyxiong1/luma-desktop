import QtQuick
import QtQuick.Window

Item {
    id: backdrop
    required property var targetWindow
    required property var appearance
    readonly property real fillFrom: targetWindow.header && targetWindow.header.materialActive
        ? targetWindow.header.materialBottom : 0

    Item {
        x: 0
        y: backdrop.fillFrom
        width: backdrop.width
        height: Math.max(0, backdrop.height - y)
        clip: y > 0
        Rectangle {
            y: -backdrop.fillFrom
            width: backdrop.width
            height: backdrop.height
            radius: backdrop.targetWindow.visibility === Window.Windowed ? backdrop.appearance.tokens.radius.large : 0
            color: backdrop.appearance.tokens.colors.window
        }
    }
}
