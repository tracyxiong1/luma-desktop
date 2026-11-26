import QtQuick
import QtQuick.Controls

Rectangle {
    id: arrangement
    required property var appearance
    required property var outputs
    required property bool canNavigate
    signal revealScale(bool primary)

    color: appearance.tokens.colors.surface
    radius: appearance.tokens.radius.large
    border.color: appearance.tokens.colors.border

    readonly property rect logicalBounds: {
        if (!outputs.length) return Qt.rect(0, 0, 1, 1)
        let left = outputs[0].x
        let top = outputs[0].y
        let right = left
        let bottom = top
        for (const output of outputs) {
            left = Math.min(left, output.x)
            top = Math.min(top, output.y)
            right = Math.max(right, output.x + output.width)
            bottom = Math.max(bottom, output.y + output.height)
        }
        return Qt.rect(left, top, Math.max(1, right - left), Math.max(1, bottom - top))
    }
    readonly property real inset: appearance.tokens.space.md
    readonly property real diagramScale: Math.max(0, Math.min(
        (width - 2 * inset) / logicalBounds.width,
        (height - 2 * inset) / logicalBounds.height))
    readonly property real leftEdge: (width - logicalBounds.width * diagramScale) / 2
    readonly property real topEdge: (height - logicalBounds.height * diagramScale) / 2

    function screenItems() {
        const items = []
        for (let i = 0; i < screens.count; ++i) {
            const item = screens.itemAt(i)
            if (item) items.push(item)
        }
        return items
    }

    Repeater {
        id: screens
        model: arrangement.outputs.length
        delegate: AbstractButton {
            id: screen
            required property int index
            readonly property var modelData: arrangement.outputs[index] ?? ({
                name: "", primary: false, x: 0, y: 0, width: 0, height: 0, scale: 1, rotation: 0
            })
            readonly property string shortName: modelData.primary ? qsTr("Primary") : qsTr("Secondary")
            readonly property int scalePercent: Math.round(modelData.scale * 100)
            readonly property string details: qsTr("%1 × %2 · %3% · %4°")
                .arg(modelData.width).arg(modelData.height)
                .arg(scalePercent).arg(modelData.rotation)
            x: arrangement.leftEdge + (modelData.x - arrangement.logicalBounds.x) * arrangement.diagramScale
            y: arrangement.topEdge + (modelData.y - arrangement.logicalBounds.y) * arrangement.diagramScale
            width: modelData.width * arrangement.diagramScale
            height: modelData.height * arrangement.diagramScale
            padding: 2
            hoverEnabled: true
            focusPolicy: arrangement.canNavigate ? Qt.StrongFocus : Qt.NoFocus
            Accessible.role: arrangement.canNavigate ? Accessible.Button : Accessible.Graphic
            Accessible.name: modelData.primary ? qsTr("Primary display") : qsTr("Secondary display")
            Accessible.description: qsTr("Logical size %1 by %2 pixels. Scale %3 percent. Rotation %4 degrees.")
                .arg(modelData.width).arg(modelData.height).arg(scalePercent).arg(modelData.rotation)
            onClicked: if (arrangement.canNavigate) arrangement.revealScale(modelData.primary)
            Keys.onReturnPressed: if (arrangement.canNavigate) arrangement.revealScale(modelData.primary)
            ToolTip.visible: hovered
            ToolTip.delay: 600
            ToolTip.text: shortName + " · " + details
            background: Rectangle {
                radius: arrangement.appearance.tokens.radius.tiny
                color: screen.modelData.primary ? arrangement.appearance.tokens.colors.selection
                                                : arrangement.appearance.tokens.colors.panel
                border.width: screen.visualFocus ? 2 : 1
                border.color: screen.visualFocus || (screen.hovered && arrangement.canNavigate)
                    ? arrangement.appearance.tokens.colors.focus : arrangement.appearance.tokens.colors.muted
            }
            contentItem: Label {
                text: screen.shortName
                visible: width >= implicitWidth && height >= implicitHeight
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
                font.pixelSize: arrangement.appearance.tokens.font.caption
                Accessible.ignored: true
            }
        }
    }
}
