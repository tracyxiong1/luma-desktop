import QtQuick
import QtQuick.Controls
import QtQuick.Shapes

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
        Rectangle {
            id: disc
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 12
            height: width
            radius: width / 2
            opacity: button.enabled ? 1 : 0.5
            readonly property color base: button.down ? Qt.darker(button.fill, 1.22) : button.fill
            readonly property real reflection: button.reflectionStrength
            color: Qt.darker(base, button.down || button.appearance.highContrast ? 1.6 : 1.13)
            // Overlap the rim to avoid a transparent seam at fractional scales.
            Rectangle {
                anchors.fill: parent
                anchors.margins: 1
                radius: width / 2
                gradient: Gradient {
                    GradientStop {
                        position: 0
                        color: Qt.tint(disc.base, Qt.rgba(1, 1, 1, disc.reflection * 0.3))
                    }
                    GradientStop { position: 0.24; color: disc.base }
                    GradientStop { position: 0.76; color: disc.base }
                    GradientStop { position: 1; color: Qt.darker(disc.base, 1 + disc.reflection * 0.12) }
                }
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
        Shape {
            x: button.centerX - width / 2
            anchors.verticalCenter: parent.verticalCenter
            width: 12
            height: width
            ShapePath {
                strokeColor: button.symbolInk
                strokeWidth: 1.45
                capStyle: ShapePath.RoundCap
                fillColor: "transparent"
                PathSvg {
                    path: button.symbol === "close" ? "M3.5 3.5L8.5 8.5M8.5 3.5L3.5 8.5"
                        : button.symbol === "minimize" ? "M2.8 6H9.2"
                        : button.symbol === "zoom" ? "M2.8 6H9.2M6 2.8V9.2" : ""
                }
            }
            ShapePath {
                strokeWidth: -1
                fillColor: button.symbolInk
                PathSvg {
                    path: button.symbol === "expand" ? "M2.7 2.7H7.6L2.7 7.6ZM9.3 9.3H4.4L9.3 4.4Z"
                        : button.symbol === "restore" ? "M5.4 5.4V1.7L1.7 5.4ZM6.6 6.6V10.3L10.3 6.6Z" : ""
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
