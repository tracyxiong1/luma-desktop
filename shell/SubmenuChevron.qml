import QtQuick

// Center the disclosure mark on the row independently of the label font.
Item {
    id: mark
    required property color ink
    implicitWidth: 10
    implicitHeight: 14
    Accessible.ignored: true

    Rectangle {
        anchors.centerIn: parent
        anchors.verticalCenterOffset: -2
        width: 7.5
        height: 1.8
        radius: 0.9
        rotation: 45
        antialiasing: true
        color: mark.ink
    }
    Rectangle {
        anchors.centerIn: parent
        anchors.verticalCenterOffset: 2
        width: 7.5
        height: 1.8
        radius: 0.9
        rotation: -45
        antialiasing: true
        color: mark.ink
    }
}
