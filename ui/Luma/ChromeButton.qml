import QtQuick
import QtQuick.Controls

Button {
    id: button
    required property var appearance
    required property color indicatorColor
    property string symbol: ""
    property bool windowActive: false
    property bool groupHovered: false
    readonly property color fill: enabled && (windowActive || hovered || visualFocus)
        ? indicatorColor : appearance.tokens.colors.chromeInactive
    implicitWidth: 24
    implicitHeight: 28
    padding: 0
    focusPolicy: Qt.TabFocus
    hoverEnabled: true
    Accessible.name: text
    background: Item {
        Rectangle {
            anchors.centerIn: parent
            width: 14; height: 14; radius: 7
            color: button.fill
            opacity: button.enabled ? 1 : 0.5
            border.width: 1
            border.color: Qt.darker(color, button.down ? 1.5 : 1.12)
        }
        Rectangle {
            anchors.fill: parent; anchors.margins: 1
            radius: 6; color: "transparent"
            border.width: button.visualFocus ? 2 : 0
            border.color: button.appearance.tokens.colors.focus
        }
    }
    contentItem: Text {
        text: button.symbol
        textFormat: Text.PlainText
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        font.pixelSize: 13
        font.bold: true
        color: button.appearance.tokens.colors.chromeSymbol
        visible: button.enabled && (button.groupHovered || button.visualFocus || button.down)
    }
    ToolTip {
        id: hint
        visible: button.hovered
        delay: 600
        text: button.text
        contentItem: Label { text: hint.text; textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: hint.palette.toolTipText }
    }
}
