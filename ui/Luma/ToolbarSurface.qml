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
    // Leave one pixel below the face for its contact shadow.
    Rectangle {
        visible: !groupFace.appearance.highContrast
        anchors.fill: parent
        anchors.bottomMargin: 1
        radius: height / 2
        gradient: Gradient {
            GradientStop { position: 0; color: groupFace.dark ? "#864e515c" : "#e8ffffff" }
            GradientStop { position: 1; color: groupFace.dark ? "#86383b44" : "#a6ffffff" }
        }
        border.color: parent.dark ? "#40ffffff" : "#ccffffff"
    }
}
