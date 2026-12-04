import QtQuick
import QtQuick.Controls

Button {
    id: control
    required property var appearance
    property bool wrapLabel: false
    readonly property var colors: appearance.tokens.colors
    hoverEnabled: true
    padding: appearance.tokens.space.xs
    leftPadding: appearance.tokens.space.sm
    rightPadding: appearance.tokens.space.sm
    contentItem: Label {
        text: control.text
        textFormat: Text.PlainText
        font: control.font
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        wrapMode: control.wrapLabel ? Text.Wrap : Text.NoWrap
        elide: control.wrapLabel ? Text.ElideNone : Text.ElideRight
        color: !control.enabled ? control.colors.disabled
            : control.down ? control.colors.onAccent : control.colors.text
        Accessible.ignored: true
    }
    background: Rectangle {
        implicitHeight: 28
        radius: control.appearance.tokens.radius.small
        color: !control.enabled ? control.colors.panel
            : control.down ? control.colors.accentPressed
            : control.hovered ? control.colors.selection : control.colors.surface
        border.color: control.activeFocus ? control.colors.focus : control.colors.border
        border.width: control.activeFocus ? 2 : 1
    }
}
