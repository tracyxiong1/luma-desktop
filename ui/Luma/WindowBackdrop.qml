import QtQuick
import QtQuick.Window

Item {
    id: backdrop
    required property var targetWindow
    required property var appearance
    readonly property real fillFrom: targetWindow.header && targetWindow.header.materialActive
        ? targetWindow.header.materialBottom : 0

    readonly property real inset: fillFrom > 0 ? targetWindow.header.sidebarSize.width : 0

    Item {
        // Files continues its translucent sidebar below the title alongside the toolbar.
        x: backdrop.inset
        y: backdrop.fillFrom
        width: Math.max(0, backdrop.width - x)
        height: Math.max(0, backdrop.height - y)
        clip: y > 0
        Rectangle {
            x: -backdrop.inset
            y: -backdrop.fillFrom
            width: backdrop.width
            height: backdrop.height
            radius: backdrop.targetWindow.visibility === Window.Windowed ? backdrop.appearance.tokens.radius.window : 0
            color: backdrop.appearance.tokens.colors.window
        }
    }
}
