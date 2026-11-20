import QtQuick
import QtQuick.Controls

Flow {
    width: 248
    spacing: 8

    Repeater {
        model: desktopWidgets.rows.length
        Rectangle {
            id: card
            required property int index
            readonly property var row: desktopWidgets.rows[index]
            width: 120
            height: 48
            radius: theme.tokens.radius.medium
            color: theme.tokens.colors.panel
            border.color: theme.tokens.colors.border
            border.width: 1
            Accessible.name: row ? row.label + ", " + row.value : ""
            Accessible.role: Accessible.StaticText

            Column {
                anchors.fill: parent
                anchors.margins: 8
                Label {
                    width: parent.width
                    text: card.row ? card.row.label : ""
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: theme.tokens.colors.muted
                }
                Label {
                    width: parent.width
                    text: card.row ? card.row.value : ""
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    font.bold: true
                    color: theme.tokens.colors.text
                }
            }
        }
    }
}
