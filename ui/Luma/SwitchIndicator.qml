import QtQuick

// Only the owner handles input and accessibility. Slide when it confirms the
// change, including when a setting or service changed outside this control.
Rectangle {
    id: track
    required property var appearance
    required property bool checked
    property bool canAnimate: true
    property bool hovered: false
    readonly property var colors: appearance.tokens.colors
    implicitWidth: 32
    implicitHeight: 20
    radius: height / 2
    color: checked ? colors.accent : appearance.highContrast ? colors.muted
        : Qt.tint(colors.surface, Qt.alpha(colors.text, hovered ? 0.60 : 0.50))
    border.width: appearance.highContrast ? 1 : 0
    border.color: colors.text
    MotionValue {
        id: slide
        targetValue: track.checked ? track.width - track.height : 0
        animated: track.canAnimate && track.visible && !track.appearance.reduceMotion
            && !track.appearance.highContrast
        duration: track.appearance.tokens.motion.control
    }
    Rectangle {
        x: 2 + slide.value
        y: 2
        width: track.height - 4
        height: width
        radius: width / 2
        color: track.checked ? track.colors.onAccent : track.colors.surface
    }
}
