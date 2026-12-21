import QtQuick

Item {
    id: surface
    required property var appearance
    readonly property bool dark: appearance.scheme === "dark"
    readonly property int corner: appearance.highContrast ? 14 : 16
    // Keep the shadow inside the client surface on software renderers.
    Repeater {
        model: surface.appearance.highContrast ? 0 : 9
        delegate: Rectangle {
            required property int index
            anchors.fill: parent
            anchors.margins: -index - 1
            transform: Translate { y: 2 + Math.round(index * 0.75) }
            radius: surface.corner + index + 1
            color: "#071225"
            opacity: (10 - index) * (surface.dark ? 0.009 : 0.005)
        }
    }
    Rectangle {
        anchors.fill: parent
        radius: surface.corner
        color: surface.appearance.tokens.colors.panel
        border.color: surface.appearance.highContrast ? surface.appearance.tokens.colors.border : "#310b1526"
        border.width: surface.appearance.highContrast ? 2 : 1
        Rectangle {
            visible: !surface.appearance.highContrast
            anchors.fill: parent
            anchors.margins: 1
            radius: surface.corner - 1
            gradient: Gradient {
                GradientStop { position: 0; color: surface.dark ? "#13ffffff" : "#8cffffff" }
                GradientStop { position: 0.45; color: surface.dark ? "#05ffffff" : "#30ffffff" }
                GradientStop { position: 1; color: "#06081732" }
            }
            border.color: surface.dark ? "#38ffffff" : "#b0ffffff"
        }
    }
}
