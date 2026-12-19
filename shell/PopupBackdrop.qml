import QtQuick

Rectangle {
    required property var appearance
    readonly property bool glass: appearance.translucentPopups && !appearance.highContrast
    readonly property color tint: appearance.tokens.colors.panel
    radius: appearance.tokens.radius.panel
    color: Qt.rgba(tint.r, tint.g, tint.b, glass
                   ? appearance.tokens.material.popupTintAlpha : 1)
    border.color: glass ? "#38131a26" : appearance.tokens.colors.border
    Rectangle {
        visible: parent.glass
        anchors.fill: parent
        anchors.margins: 1
        radius: parent.radius - 1
        color: "transparent"
        border.color: appearance.scheme === "dark" ? "#38ffffff" : "#99ffffff"
    }
}
