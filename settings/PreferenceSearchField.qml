import QtQuick
import QtQuick.Controls
import "../ui/Luma" as Luma

TextField {
    id: field
    property bool sidebar: false
    selectByMouse: true
    Keys.priority: Keys.BeforeItem
    Keys.onPressed: event => Luma.TextCommands.handle(field, event)
    leftPadding: 28
    rightPadding: 9
    background: Rectangle {
        implicitHeight: field.Window.height < 180 ? 24 : 29
        radius: theme.highContrast ? 9 : height / 2
        color: field.activeFocus || theme.highContrast || !field.sidebar
            ? theme.tokens.colors.surface : theme.scheme === "dark" ? "#38000000" : "#aaffffff"
        border.width: field.activeFocus ? 2 : 1
        border.color: field.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        Rectangle {
            x: 10
            y: Math.round((parent.height - 12) / 2)
            width: 10
            height: 10
            radius: 5
            color: "transparent"
            border.width: 1.5
            border.color: theme.tokens.colors.muted
            Rectangle {
                x: 8
                y: 8
                width: 6
                height: 2
                radius: 1
                rotation: 45
                transformOrigin: Item.Left
                color: parent.border.color
            }
        }
    }
}
