import QtQuick

Item {
    id: surface
    required property var appearance
    // Keep the shadow inside the client surface on software renderers.
    Repeater {
        model: surface.appearance.highContrast ? 0 : 9
        delegate: Rectangle {
            required property int index
            anchors.fill: parent
            anchors.margins: -index - 1
            transform: Translate { y: 2 + index / 3 }
            radius: 15 + index
            color: "#071225"
            opacity: (10 - index) * 0.004
        }
    }
    Rectangle {
        anchors.fill: parent
        radius: 14
        color: surface.appearance.tokens.colors.panel
        border.color: surface.appearance.highContrast ? surface.appearance.tokens.colors.border : "#310b1526"
        border.width: surface.appearance.highContrast ? 2 : 1
        Rectangle {
            visible: !surface.appearance.highContrast
            anchors.fill: parent
            anchors.margins: 1
            radius: 13
            color: "transparent"
            border.color: surface.appearance.scheme === "dark" ? "#38ffffff" : "#b0ffffff"
        }
    }
}
