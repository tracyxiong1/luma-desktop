import QtQuick
import QtQuick.Controls

ApplicationWindow {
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
}
