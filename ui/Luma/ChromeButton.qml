import QtQuick
import QtQuick.Controls

Button {
    id: button
    required property var appearance
    required property color indicatorColor
    required property string symbol
    // Align the disc, modified marker and hover glyph on one pixel grid.
    property int opticalOffset: 0
    readonly property int centerX: Math.floor(width / 2) + opticalOffset
    readonly property color symbolInk: appearance.highContrast ? appearance.tokens.colors.chromeSymbol
        : symbol === "close" ? "#641411" : symbol === "minimize" ? "#754800" : "#065b1d"
    property bool documentModified: false
    property bool windowActive: false
    property bool groupHovered: false
    readonly property bool colored: enabled && (windowActive || groupHovered || visualFocus || down)
    readonly property color fill: colored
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
            id: disc
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 12; height: 12; radius: 6
            color: button.down ? Qt.darker(button.fill, 1.22) : button.fill
            // Concentrate the reflection at the rim so the glyph stays on solid color.
            gradient: button.colored && !button.appearance.highContrast && !button.down
                ? rimLight : null
            Gradient {
                id: rimLight
                GradientStop { position: 0; color: Qt.tint(disc.color, "#60ffffff") }
                GradientStop { position: 0.28; color: disc.color }
                GradientStop { position: 0.72; color: disc.color }
                GradientStop { position: 1; color: Qt.darker(disc.color, 1.16) }
            }
            opacity: button.enabled ? 1 : 0.5
            border.width: 1
            border.color: Qt.darker(color, button.down || button.appearance.highContrast ? 1.6 : 1.13)
        }
        Rectangle {
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 4; height: 4; radius: 2
            visible: button.documentModified && button.enabled
            opacity: 1 - symbolReveal.value
            // The inactive disc turns gray even when the document is still dirty.
            color: button.colored || button.appearance.highContrast ? button.symbolInk
                : button.appearance.scheme === "dark" ? "#f4f4f6" : "#45454a"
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
        // Saving removes the dot immediately. Keep a legible symbol on that same frame.
        animated: button.visible && button.enabled && !button.appearance.reduceMotion
            && !button.appearance.highContrast
        // Keep the dirty-document dot until the user targets the controls.
        targetValue: button.enabled && (button.groupHovered || button.visualFocus || button.down
            || (button.appearance.highContrast && !button.documentModified)) ? 1 : 0
    }
    contentItem: Item {
        visible: button.enabled && symbolReveal.value > 0
        opacity: symbolReveal.value
        transform: Translate { y: (1 - symbolReveal.value) * 2 }
        Accessible.ignored: true
        Canvas {
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 36
            height: 36
            scale: 1 / 3
            readonly property color ink: button.symbolInk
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
                } else if (shape === "minimize" || shape === "zoom") {
                    if (shape === "zoom") {
                        pen.moveTo(6, 2.8)
                        pen.lineTo(6, 9.2)
                    }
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
    WindowHint {
        id: hint
        appearance: button.appearance
        visible: button.hovered && !button.down && (button.symbol === "close" || button.symbol === "minimize")
        delay: 600
        // Hidden tooltip objects must not publish another copy of the button name.
        text: button.hovered || visible ? button.text : ""
    }
}
