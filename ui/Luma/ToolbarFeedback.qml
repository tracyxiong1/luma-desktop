import QtQuick
import QtQuick.Controls

Rectangle {
    id: feedback
    required property ToolButton button
    required property var appearance
    property bool grouped: true
    property bool outlined: false
    property bool pressed: button.down
    readonly property bool hovered: button.enabled && button.hovered
    readonly property bool dark: appearance.scheme === "dark"
    readonly property var colors: appearance.tokens.colors
    readonly property bool focusRing: button.enabled && button.visualFocus
    radius: grouped ? height / 2 : 7
    // Only fade the hover wash. Press, keyboard focus and disabled state are immediate.
    MotionValue {
        id: wash
        targetValue: !feedback.button.enabled ? 0
            : feedback.pressed ? (feedback.dark ? 0.23 : 0.17)
            : feedback.hovered ? (feedback.dark ? 0.13 : 0.09) : 0
        animated: feedback.grouped && feedback.button.enabled && !feedback.pressed
            && !feedback.appearance.reduceMotion && !feedback.appearance.highContrast
        duration: 85
    }
    color: grouped ? Qt.alpha(colors.text, wash.value)
        : button.enabled && pressed ? colors.sidebar
        : hovered ? colors.surface : "transparent"
    border.width: focusRing ? 2 : appearance.highContrast && (outlined || hovered) ? 1 : 0
    border.color: focusRing ? colors.focus : colors.border
}
