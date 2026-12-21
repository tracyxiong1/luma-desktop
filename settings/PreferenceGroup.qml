import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Pane {
    default property alias rows: stack.data
    Layout.fillWidth: true
    Layout.leftMargin: theme.tokens.space.page
    Layout.rightMargin: theme.tokens.space.page
    padding: 1
    contentItem: ColumnLayout {
        id: stack
        spacing: 0
    }
    background: Rectangle {
        radius: 11
        color: theme.tokens.colors.surface
        border.color: theme.highContrast ? theme.tokens.colors.text : Qt.alpha(theme.tokens.colors.text, 0.10)
    }
}
