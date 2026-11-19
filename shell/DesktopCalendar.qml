import QtQuick
import QtQuick.Controls

Rectangle {
    id: root
    readonly property var page: desktopCalendar.page
    readonly property int cellWidth: 32
    readonly property int cellHeight: 24
    readonly property int inset: 12
    width: 7 * cellWidth + 2 * inset
    height: content.implicitHeight + 2 * inset
    radius: theme.tokens.radius.medium
    color: theme.tokens.colors.panel
    border.width: 1
    border.color: theme.tokens.colors.border
    Accessible.name: visible ? qsTr("Calendar. Today is %1").arg(page.today) : ""
    Accessible.role: Accessible.StaticText

    function diagnostics() {
        if (!visible) return {shown: false}
        const index = page.days.indexOf(page.day)
        const cell = grid.mapToItem(parent, (index % 7) * cellWidth, Math.floor(index / 7) * cellHeight)
        return {shown: true, date: page.iso, month: page.month, weekdays: page.weekdays, days: page.days,
                x: x, y: y, width: width, height: height,
                today: {x: cell.x + 3, y: cell.y + 1, width: cellWidth - 6, height: cellHeight - 2},
                highlight: theme.tokens.colors.accent}
    }

    Column {
        id: content
        x: root.inset
        y: root.inset
        spacing: 6
        Label {
            width: 7 * root.cellWidth
            text: root.visible ? root.page.month + " " + root.page.year : ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            font.pixelSize: theme.tokens.font.title
            font.bold: true
            color: theme.tokens.colors.text
        }
        Row {
            Repeater {
                model: root.visible ? root.page.weekdays : []
                Label {
                    required property string modelData
                    width: root.cellWidth
                    height: 22
                    text: modelData
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: theme.tokens.colors.muted
                }
            }
        }
        Grid {
            id: grid
            columns: 7
            Repeater {
                model: root.visible ? root.page.dayLabels : []
                Item {
                    required property int index
                    required property string modelData
                    readonly property bool today: root.page.days && root.page.days[index] === root.page.day
                    width: root.cellWidth
                    height: root.cellHeight
                    Rectangle {
                        visible: parent.today
                        anchors.fill: parent
                        anchors.leftMargin: 3
                        anchors.rightMargin: 3
                        anchors.topMargin: 1
                        anchors.bottomMargin: 1
                        radius: theme.tokens.radius.small
                        color: theme.tokens.colors.accent
                    }
                    Label {
                        anchors.fill: parent
                        text: parent.modelData
                        textFormat: Text.PlainText
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        color: parent.today ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                        font.bold: parent.today
                    }
                }
            }
        }
    }
}
