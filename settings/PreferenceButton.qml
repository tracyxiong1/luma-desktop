import QtQuick
import QtQuick.Controls
import "../ui/Luma" as Luma

Luma.ActionButton {
    id: action
    appearance: theme
    primary: highlighted && enabled
    pill: true
    suppressHover: Window.window?.pageInMotion ?? false
    horizontalPadding: padding
    verticalPadding: padding
    implicitWidth: Math.max(80, contentItem.implicitWidth + 28)
    implicitHeight: Math.max(30, contentItem.implicitHeight + 10)
    contentItem: Label {
        text: action.text
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        color: action.accented ? theme.tokens.colors.onAccent
            : action.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
    }
}
