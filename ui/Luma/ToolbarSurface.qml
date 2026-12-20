import QtQuick

Rectangle {
    id: groupFace
    required property var appearance
    required property bool windowActive
    opacity: windowActive || appearance.highContrast ? 1 : 0.55
    height: 32
    radius: height / 2
    readonly property bool dark: appearance.scheme === "dark"
    border.color: appearance.highContrast ? appearance.tokens.colors.border : "transparent"
    color: appearance.highContrast ? appearance.tokens.colors.surface : dark ? "#36000000" : "#180c1931"
    // The lower pixel of the base remains visible as a contact shadow.
    // Keep the edge light directional so dark groups don't get a white outline.
    Rectangle {
        id: rim
        visible: !groupFace.appearance.highContrast
        anchors.fill: parent
        anchors.bottomMargin: 1
        radius: height / 2
        antialiasing: true
        gradient: Gradient {
            GradientStop { position: 0; color: groupFace.dark ? "#45ffffff" : "#ffffff" }
            GradientStop { position: 0.16; color: groupFace.dark ? "#18ffffff" : "#b8ffffff" }
            GradientStop { position: 0.78; color: groupFace.dark ? "#0fffffff" : "#58ffffff" }
            GradientStop { position: 1; color: groupFace.dark ? "#22ffffff" : "#afffffff" }
        }
    }
    Rectangle {
        visible: rim.visible
        anchors.fill: rim
        anchors.margins: 1
        radius: height / 2
        antialiasing: true
        // The translucent face lets the selected tab tint show through.
        gradient: Gradient {
            GradientStop { position: 0; color: groupFace.dark ? "#d13d414b" : "#f2ffffff" }
            GradientStop { position: 0.55; color: groupFace.dark ? "#bc383c46" : "#aaffffff" }
            GradientStop { position: 1; color: groupFace.dark ? "#bf3b3e48" : "#d6ffffff" }
        }
    }
}
