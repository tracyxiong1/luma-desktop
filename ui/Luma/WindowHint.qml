import QtQuick
import QtQuick.Controls
import QtQuick.Window

ToolTip {
    id: hint
    required property var appearance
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
        maximumLineCount: 3
        elide: Text.ElideRight
        color: hint.appearance.tokens.colors.text
        Accessible.ignored: true
    }
    background: Item {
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
            anchors.fill: parent
            radius: 9
            color: hint.appearance.tokens.colors.panel
            border.color: hint.appearance.highContrast ? hint.appearance.tokens.colors.text
                : hint.appearance.scheme === "dark" ? "#48ffffff" : "#35071326"
        }
    }
}
