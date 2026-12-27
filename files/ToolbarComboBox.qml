import QtQuick
import QtQuick.Controls

ComboBox {
    id: control
    property bool keyboardNavigation: false
    property point keyPosition: Qt.point(-1, -1)
    hoverEnabled: !keyboardNavigation

    // The popup can settle under the opening click after the first key.
    // Leave navigation and activation to ComboBox, but ignore stationary hover.
    Keys.onPressed: event => {
        if (!popup.visible || keyboardNavigation) return
        if (event.key !== Qt.Key_Home && event.key !== Qt.Key_End
                && event.key !== Qt.Key_Up && event.key !== Qt.Key_Down
                && !event.text.trim()) return
        keyPosition = menuPointer.hovered ? menuPointer.point.scenePosition : buttonPointer.point.scenePosition
        keyboardNavigation = true
    }
    HoverHandler { id: buttonPointer }
    HoverHandler {
        id: menuPointer
        parent: control.popup.contentItem
        enabled: control.popup.visible
        onPointChanged: {
            if (!hovered || !control.keyboardNavigation) return
            const here = point.scenePosition
            if (here.x !== control.keyPosition.x || here.y !== control.keyPosition.y)
                control.keyboardNavigation = false
        }
    }
    Connections {
        target: control.popup
        function onClosed() { control.keyboardNavigation = false }
    }
}
