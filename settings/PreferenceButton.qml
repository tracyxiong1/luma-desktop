import QtQuick
import QtQuick.Controls

Button {
    id: action
    implicitWidth: Math.max(80, contentItem.implicitWidth + 28)
    implicitHeight: Math.max(30, contentItem.implicitHeight + 10)
    readonly property bool primary: highlighted && enabled
    contentItem: Label {
        text: action.text
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        color: action.primary ? theme.tokens.colors.onAccent
            : action.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
    }
    background: Rectangle {
        radius: height / 2
        color: action.primary ? (action.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
            : action.enabled && (action.down || action.hovered) ? theme.tokens.colors.selection : theme.tokens.colors.surface
        border.width: action.primary ? 0 : 1
        border.color: theme.tokens.colors.border
        Rectangle {
            visible: action.visualFocus
            anchors.fill: parent
            anchors.margins: -3
            radius: height / 2
            color: "transparent"
            border.width: 2
            border.color: theme.tokens.colors.focus
        }
    }
}
