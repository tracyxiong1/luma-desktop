import QtQuick
import QtQuick.Controls

Button {
    id: button
    required property var appearance
    required property color indicatorColor
    required property string symbol
    property bool documentModified: false
    property bool windowActive: false
    property bool groupHovered: false
    readonly property color fill: enabled && (windowActive || groupHovered || visualFocus || down)
        ? indicatorColor : appearance.tokens.colors.chromeInactive
    readonly property alias symbolMotion: symbolReveal
    implicitWidth: 21
    implicitHeight: 28
    padding: 0
    focusPolicy: Qt.TabFocus
    hoverEnabled: true
    Accessible.name: text
    Accessible.description: documentModified ? qsTr("Unsaved changes") : ""
    background: Item {
        Rectangle {
            anchors.centerIn: parent
            width: 13; height: 13; radius: 6.5
            color: button.down ? Qt.darker(button.fill, 1.22) : button.fill
            opacity: button.enabled ? 1 : 0.5
            border.width: 1
            border.color: Qt.darker(color, button.down ? 1.6 : 1.08)
        }
        Rectangle {
            anchors.centerIn: parent
            width: 5; height: 5; radius: 2.5
            visible: button.documentModified && button.enabled
            opacity: 1 - symbolReveal.value
            color: button.appearance.tokens.colors.chromeSymbol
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
    contentItem: Item {
        visible: button.enabled && symbolReveal.value > 0
        opacity: symbolReveal.value
        transform: Translate { y: (1 - symbolReveal.value) * 2 }
        Accessible.ignored: true
        Canvas {
            anchors.centerIn: parent
            width: 36
            height: 36
            scale: 1 / 3
            readonly property color ink: button.appearance.tokens.colors.chromeSymbol
            readonly property string shape: button.symbol
            onInkChanged: requestPaint()
            onShapeChanged: requestPaint()
            onVisibleChanged: if (visible) requestPaint()
            onPaint: {
                const pen = getContext("2d")
                pen.reset()
                pen.scale(3, 3)
                pen.fillStyle = ink
                pen.strokeStyle = ink
                pen.lineWidth = 1.45
                pen.lineCap = "round"
                pen.beginPath()
                if (shape === "close") {
                    pen.moveTo(3.5, 3.5)
                    pen.lineTo(8.5, 8.5)
                    pen.moveTo(8.5, 3.5)
                    pen.lineTo(3.5, 8.5)
                    pen.stroke()
                } else if (shape === "minimize") {
                    pen.moveTo(2.8, 6)
                    pen.lineTo(9.2, 6)
                    pen.stroke()
                } else {
                    pen.translate(6, 6)
                    for (let i = 0; i < 2; ++i) {
                        if (shape === "expand") {
                            pen.moveTo(-3.3, -3.3)
                            pen.lineTo(1.6, -3.3)
                            pen.lineTo(-3.3, 1.6)
                        } else {
                            pen.moveTo(-0.6, -0.6)
                            pen.lineTo(-0.6, -4.3)
                            pen.lineTo(-4.3, -0.6)
                        }
                        pen.closePath()
                        pen.rotate(Math.PI)
                    }
                    pen.fill()
                }
            }
        }
    }
    ToolTip {
        id: hint
        visible: button.hovered && button.symbol !== "expand" && button.symbol !== "restore"
        delay: 600
        // Hidden tooltip objects must not publish another copy of the button name.
        text: button.hovered || visible ? button.text : ""
        contentItem: Label { text: hint.text; textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: hint.palette.toolTipText }
    }
}
