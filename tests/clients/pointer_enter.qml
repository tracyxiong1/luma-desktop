import QtQuick
import QtQuick.Controls

ApplicationWindow {
    id: window
    property bool dragProbe: false
    width: 400
    height: 260
    visible: true
    title: "Luma pointer enter probe"
    color: "#202126"
    property alias hovering: control.hovered
    property int clicks: 0

    Button {
        id: control
        x: 20
        y: 20
        width: 116
        height: 40
        text: "Hover"
        hoverEnabled: true
        onClicked: clicks++
        background: Rectangle { color: control.hovered ? "#e2a74f" : "#4979e6" }
    }

    // Outside the hover/click path. Nothing accepts this private type.
    MouseArea {
        enabled: window.dragProbe
        x: 240; y: 160; width: 140; height: 80
        property real pressX: 0
        onPressed: mouse => pressX = mouse.x
        onPositionChanged: mouse => {
            if (pressed && !Drag.active && mouse.x - pressX > Qt.styleHints.startDragDistance) {
                Drag.mimeData = ({ "application/x-luma-serial-probe": "probe" })
                Drag.active = true
            }
        }
        Drag.dragType: Drag.Automatic
        Drag.supportedActions: Qt.CopyAction
        Drag.onDragFinished: Drag.active = false
    }
}
