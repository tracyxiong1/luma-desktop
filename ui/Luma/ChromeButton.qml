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
    readonly property alias symbolMotion: symbolReveal
    implicitWidth: 21
    implicitHeight: 28
    padding: 0
    focusPolicy: Qt.TabFocus
    hoverEnabled: true
    Accessible.name: text
    background: Item {
        Rectangle {
            anchors.centerIn: parent
            width: 13; height: 13; radius: 6.5
            color: button.fill
            opacity: button.enabled ? 1 : 0.5
            border.width: 1
            border.color: Qt.darker(color, button.down ? 1.6 : 1.08)
        }
        Rectangle {
            anchors.fill: parent; anchors.margins: 1
            radius: 6; color: "transparent"
            border.width: button.visualFocus ? 2 : 0
            border.color: button.appearance.tokens.colors.focus
        }
    }
    MotionValue {
        id: symbolReveal
        duration: button.appearance.tokens.motion.control
        animated: button.visible && button.enabled && !button.appearance.reduceMotion
        targetValue: button.enabled && (button.groupHovered || button.visualFocus || button.down) ? 1 : 0
    }
    contentItem: Text {
        text: button.symbol
        textFormat: Text.PlainText
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        font.pixelSize: 12
        font.bold: true
        color: button.appearance.tokens.colors.chromeSymbol
        visible: button.enabled && symbolReveal.value > 0
        opacity: symbolReveal.value
        transform: Translate { y: (1 - symbolReveal.value) * 2 }
        Accessible.ignored: true
    }
    ToolTip {
        id: hint
        visible: button.hovered
        delay: 600
        // Hidden tooltip objects must not publish another copy of the button name.
        text: button.hovered || visible ? button.text : ""
        contentItem: Label { text: hint.text; textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: hint.palette.toolTipText }
    }
}
