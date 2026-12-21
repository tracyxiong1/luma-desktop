import QtQuick
import QtQuick.Controls

Button {
    id: button
    required property var appearance
    required property color indicatorColor
    required property string symbol
    property string hintText: text
    // Align the disc, modified marker and hover glyph on one pixel grid.
    property int opticalOffset: 0
    readonly property int centerX: Math.floor(width / 2) + opticalOffset
    readonly property color symbolInk: appearance.highContrast ? appearance.tokens.colors.chromeSymbol
        : symbol === "close" ? "#641411" : symbol === "minimize" ? "#754800" : "#065b1d"
    property bool documentModified: false
    property bool windowActive: false
    property bool groupHovered: false
    property MotionValue activation: MotionValue {
        targetValue: button.windowActive ? 1 : 0
        duration: button.appearance.tokens.motion.control
        animated: button.visible && button.enabled && !button.appearance.reduceMotion
            && !button.appearance.highContrast
    }
    // A fully revealed glyph keeps its disc colored across focus changes.
    readonly property real colorAmount: activation.value + (1 - activation.value) * symbolReveal.value
    readonly property color fill: {
        const neutral = appearance.tokens.colors.chromeInactive
        if (!enabled) return neutral
        if (activation.value === 1 || visualFocus || down) return indicatorColor
        if (appearance.highContrast || appearance.reduceMotion)
            return groupHovered ? indicatorColor : neutral
        // Use the glyph's clock in both directions, including a mid-hover reversal.
        return Qt.tint(neutral, Qt.rgba(indicatorColor.r, indicatorColor.g,
                                       indicatorColor.b, colorAmount))
    }
    // Only the resting active disc reflects light. Follow the glyph through
    // reversals so crossing the controls never switches the gradient abruptly.
    readonly property real reflectionStrength: enabled && !down && !appearance.highContrast
        ? activation.value * (1 - symbolReveal.value) : 0
    readonly property alias symbolMotion: symbolReveal
    implicitWidth: 21
    implicitHeight: 28
    padding: 0
    focusPolicy: Qt.TabFocus
    hoverEnabled: true
    Accessible.name: text
    Accessible.description: documentModified ? qsTr("Unsaved changes") : ""
    background: Item {
        // The first scene graph frame can precede the Canvas texture upload.
        // Keep the disc visible until the detailed rim is available.
        Rectangle {
            visible: !disc.paintedOnce
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 12
            height: width
            radius: width / 2
            color: disc.base
            border.color: Qt.darker(color, disc.strongEdge ? 1.6 : 1.13)
            opacity: disc.opacity
        }
        Canvas {
            id: disc
            property bool paintedOnce: false
            onPainted: paintedOnce = true
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            // Sample the circular rim above logical resolution on fractional outputs.
            width: 24; height: 24
            scale: 0.5
            antialiasing: true
            opacity: button.enabled ? 1 : 0.5
            readonly property color base: button.down ? Qt.darker(button.fill, 1.22) : button.fill
            readonly property bool strongEdge: button.down || button.appearance.highContrast
            readonly property real reflection: button.reflectionStrength
            onBaseChanged: requestPaint()
            onStrongEdgeChanged: requestPaint()
            onReflectionChanged: requestPaint()
            onVisibleChanged: if (visible) requestPaint()
            onPaint: {
                const p = getContext("2d")
                p.reset()
                p.scale(2, 2)
                // Paint the rim first so the face meets it without a gap.
                p.beginPath()
                p.arc(6, 6, 6, 0, Math.PI * 2)
                p.fillStyle = Qt.darker(base, strongEdge ? 1.6 : 1.13)
                p.fill()
                p.beginPath()
                p.arc(6, 6, 5, 0, Math.PI * 2)
                if (reflection) {
                    const light = p.createLinearGradient(0, 0, 0, 12)
                    light.addColorStop(0, Qt.tint(base, Qt.rgba(1, 1, 1, reflection * 96 / 255)))
                    light.addColorStop(0.28, base)
                    light.addColorStop(0.72, base)
                    light.addColorStop(1, Qt.darker(base, 1 + reflection * 0.16))
                    p.fillStyle = light
                } else {
                    p.fillStyle = base
                }
                p.fill()
            }
        }
        Rectangle {
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 4; height: 4; radius: 2
            visible: button.documentModified && button.enabled
            opacity: 1 - symbolReveal.value
            // Fade the inactive dot towards the cross ink on the same clock
            // as the disc, including when the pointer reverses direction.
            readonly property color neutralInk: button.appearance.scheme === "dark" ? "#f4f4f6" : "#45454a"
            color: button.appearance.highContrast ? button.symbolInk
                : Qt.tint(neutralInk, Qt.rgba(button.symbolInk.r, button.symbolInk.g,
                                              button.symbolInk.b, button.colorAmount))
        }
        Rectangle {
            // Follow the optical center, leaving two pixels clear around the disc.
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 20
            height: width
            radius: width / 2
            color: "transparent"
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
        // Keep the glyph centred on the disc throughout the crossfade.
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
        visible: button.hovered && !button.down && (button.symbol === "close" || button.symbol === "minimize"
                                                    || button.symbol === "zoom")
        delay: 600
        // Hidden tooltip objects must not publish another copy of the button name.
        text: button.hovered || visible ? button.hintText : ""
    }
}
