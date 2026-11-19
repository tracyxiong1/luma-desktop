import QtQuick

Rectangle {
    required property var appearance
    readonly property color tint: appearance.tokens.colors.panel
    radius: appearance.tokens.radius.panel
    color: Qt.rgba(tint.r, tint.g, tint.b, appearance.translucentPopups && !appearance.highContrast
                   ? appearance.tokens.material.popupTintAlpha : 1)
    border.color: appearance.tokens.colors.border
}
