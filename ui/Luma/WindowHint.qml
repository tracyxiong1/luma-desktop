import QtQuick
import QtQuick.Controls
import QtQuick.Window

ToolTip {
    id: hint
    required property var appearance
    property int lineLimit: 3
    // Keep the hint inside the client and below the hovered title control.
    popupType: Popup.Item
    margins: 6
    x: Math.round((parent.width - width) / 2)
    y: parent.height + 5
    width: Math.min(implicitWidth, 340, Math.max(1, (parent.Window.window?.width ?? 352) - 12))
    delay: 500
    padding: 6
    horizontalPadding: 10
    contentItem: Label {
        text: hint.text
        textFormat: Text.PlainText
        font.pixelSize: hint.appearance.tokens.font.small
        wrapMode: Text.Wrap
        maximumLineCount: hint.lineLimit
        elide: Text.ElideRight
        color: hint.appearance.tokens.colors.text
        Accessible.ignored: true
    }
    background: Item {
        id: surface
        // Popup.Item can shift sideways to stay within the client margins.
        // Map back to the control after placement, including a flipped popup.
        readonly property point target: {
            if (!hint.visible || !hint.parent || !parent) return Qt.point(0, 0)
            const origin = hint.parent.mapToItem(null, hint.parent.width / 2, hint.parent.height / 2)
            return Qt.point(origin.x - parent.x, origin.y - parent.y)
        }
        readonly property bool above: target.y >= height
        readonly property int tipX: Math.round(Math.max(14, Math.min(width - 14, target.x)))
        Repeater {
            model: hint.appearance.highContrast ? 0 : 4
            delegate: Rectangle {
                required property int index
                anchors.fill: parent
                anchors.margins: -index - 1
                transform: Translate { y: 1 + index / 2 }
                radius: 10 + index
                color: "#10071326"
            }
        }
        Rectangle {
            id: face
            anchors.fill: parent
            radius: 10
            color: hint.appearance.tokens.colors.panel
            border.color: hint.appearance.highContrast ? hint.appearance.tokens.colors.text
                : hint.appearance.scheme === "dark" ? "#48ffffff" : "#35071326"
        }
        Item {
            visible: surface.width >= 32 && (surface.target.y < 0 || surface.above)
            width: 12
            height: 6
            clip: true
            x: surface.tipX - width / 2
            y: surface.above ? parent.height - 1 : 1 - height
            Rectangle {
                width: 8
                height: 8
                x: (parent.width - width) / 2
                y: (surface.above ? 0 : parent.height) - height / 2
                rotation: 45
                radius: 1
                color: face.color
                border.color: face.border.color
            }
        }
    }
}
