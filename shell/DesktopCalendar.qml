import QtQuick
import QtQuick.Controls

Rectangle {
    id: root
    readonly property var page: desktopCalendar.page
    readonly property int cellWidth: 26
    readonly property int cellHeight: 24
    readonly property int inset: 14
    readonly property bool dark: theme.scheme === "dark"
    readonly property color marker: theme.highContrast ? theme.tokens.colors.accent : "#d82938"
    readonly property color secondary: theme.highContrast ? theme.tokens.colors.text
        : dark ? "#cad0db" : "#515864"
    width: 7 * cellWidth + 2 * inset
    height: content.implicitHeight + 2 * inset
    radius: 22
    color: theme.highContrast ? theme.tokens.colors.panel : "transparent"
    border.width: theme.highContrast ? 1 : 0
    border.color: theme.tokens.colors.border
    // Draw on the wallpaper surface so the soft edge cannot steal input.
    Canvas {
        anchors.fill: parent
        anchors.margins: -12
        visible: !theme.highContrast
        antialiasing: true
        readonly property bool dark: root.dark
        onDarkChanged: requestPaint()
        onVisibleChanged: if (visible) requestPaint()
        onHeightChanged: requestPaint()
        onPaint: {
            const ctx = getContext("2d")
            ctx.reset()
            const w = root.width, h = root.height
            for (let i = 8; i > 0; --i) {
                ctx.beginPath()
                ctx.roundedRect(12-i, 12-i+i*0.45, w+2*i, h+2*i, root.radius+i, root.radius+i)
                ctx.fillStyle = i < 3 ? "#0b05132a" : "#0405132a"
                ctx.fill()
            }
            const tint = ctx.createLinearGradient(0, 12, 0, h+12)
            tint.addColorStop(0, dark ? "#ee303239" : "#f5ffffff")
            tint.addColorStop(1, dark ? "#e51c1e24" : "#e2f5f7fd")
            ctx.beginPath()
            ctx.roundedRect(12.5, 12.5, w-1, h-1, root.radius, root.radius)
            ctx.fillStyle = tint
            ctx.fill()
            ctx.strokeStyle = dark ? "#48ffffff" : "#adffffff"
            ctx.stroke()
        }
    }
    Accessible.name: visible ? qsTr("Calendar. Today is %1").arg(page.today) : ""
    Accessible.role: Accessible.StaticText

    function diagnostics() {
        if (!visible || !page.days) return {shown: false}
        const index = page.days.indexOf(page.day)
        const cell = grid.mapToItem(parent, (index % 7) * cellWidth, Math.floor(index / 7) * cellHeight)
        return {shown: true, date: page.iso, month: page.month, heading: headingLabel.text, weekdays: page.weekdays, days: page.days,
                x: x, y: y, width: width, height: height,
                weeks: page.weeks, today: {x: cell.x + 2, y: cell.y + 1, width: 22, height: 22},
                highlight: marker.toString()}
    }

    Column {
        id: content
        x: root.inset
        y: root.inset
        spacing: 3
        Label {
            id: headingLabel
            width: 7 * root.cellWidth
            text: root.visible ? root.page.heading ?? "" : ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            leftPadding: 5
            font.pixelSize: 15
            font.bold: true
            color: theme.highContrast ? theme.tokens.colors.text : root.dark ? "#ff8587" : "#b71b2b"
        }
        Row {
            Repeater {
                model: root.visible ? root.page.initials : []
                Label {
                    required property string modelData
                    width: root.cellWidth
                    height: 18
                    font.pixelSize: 11
                    font.weight: Font.DemiBold
                    text: modelData
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: root.secondary
                }
            }
        }
        Grid {
            id: grid
            columns: 7
            Repeater {
                model: root.visible && root.page.dayLabels ? root.page.dayLabels.slice(0, 7 * root.page.weeks) : []
                Item {
                    required property int index
                    required property string modelData
                    readonly property bool today: !!root.page.days && root.page.days[index] === root.page.day
                    width: root.cellWidth
                    height: root.cellHeight
                    Rectangle {
                        visible: parent.today
                        anchors.centerIn: parent
                        width: 22
                        height: 22
                        radius: 11
                        color: root.marker
                    }
                    Label {
                        anchors.fill: parent
                        text: parent.modelData
                        textFormat: Text.PlainText
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        color: parent.today ? (theme.highContrast ? theme.tokens.colors.onAccent : "white")
                            : root.page.restColumns?.[parent.index % 7] ? root.secondary : theme.tokens.colors.text
                        font.pixelSize: 13
                        font.bold: parent.today
                    }
                }
            }
        }
    }
}
