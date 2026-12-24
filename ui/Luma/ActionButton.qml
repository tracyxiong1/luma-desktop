import QtQuick
import QtQuick.Controls

Button {
    id: control
    required property var appearance
    property bool primary: false
    readonly property var colors: appearance.tokens.colors
    readonly property bool accented: primary && enabled
    hoverEnabled: true
    horizontalPadding: appearance.tokens.space.sm
    verticalPadding: appearance.tokens.space.xxs
    palette.buttonText: accented ? colors.onAccent : colors.text
    palette.disabled.buttonText: colors.disabled

    background: Rectangle {
        implicitWidth: 64
        implicitHeight: 24
        radius: control.appearance.tokens.radius.small
        color: control.accented
            ? (control.down ? control.colors.accentPressed : control.colors.accent)
            : !control.enabled ? control.colors.panel
            : control.down ? control.colors.selection
            : control.hovered ? control.colors.header : control.colors.surface
        border.width: control.appearance.highContrast || control.visualFocus ? 2 : 1
        border.color: control.visualFocus
            ? (control.accented ? control.colors.focusContrast : control.colors.focus)
            : control.accented ? control.colors.accentPressed
            : control.hovered && control.enabled ? control.colors.muted : control.colors.border
    }
}
