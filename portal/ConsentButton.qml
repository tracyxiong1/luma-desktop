import QtQuick
import QtQuick.Controls

Item {
    id: control
    required property string label
    property bool primary: false
    property int pressedKey: 0
    property rect pointerBounds: Qt.rect(x, y, width, height)
    property int pointerChoice: -1
    property int decisionRevision: 0
    property bool pointerArmed: false
    signal activated()
    implicitWidth: caption.implicitWidth + 26
    implicitHeight: 36
    activeFocusOnTab: true
    Accessible.role: Accessible.Button
    Accessible.name: label

    // A press belongs to the choice that was visible when it began.
    function cancelPending() {
        pointerArmed = false
        pressedKey = 0
    }
    onActiveFocusChanged: { if (!activeFocus) pressedKey = 0 }
    onPointerBoundsChanged: pointerArmed = false
    onPointerChoiceChanged: cancelPending()
    onDecisionRevisionChanged: cancelPending()
    onEnabledChanged: if (!enabled) cancelPending()
    Keys.onPressed: event => {
        if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
            if (!event.isAutoRepeat) pressedKey = event.key
            event.accepted = true
        }
    }
    Keys.onReleased: event => {
        if (pressedKey && pressedKey === event.key && !event.isAutoRepeat) {
            pressedKey = 0
            event.accepted = true
            activated()
        }
    }
    TapHandler {
        id: tap
        acceptedButtons: Qt.LeftButton
        gesturePolicy: TapHandler.WithinBounds
        onPressedChanged: if (pressed) control.pointerArmed = true
        onCanceled: control.pointerArmed = false
        onTapped: {
            const armed = control.pointerArmed
            control.pointerArmed = false
            if (armed) control.activated()
        }
    }
    Rectangle {
        anchors.fill: parent
        radius: 7
        readonly property bool pressed: (tap.pressed && control.pointerArmed) || control.pressedKey !== 0
        color: control.primary
            ? (pressed ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
            : (pressed ? theme.tokens.colors.selection : theme.tokens.colors.surface)
        border.width: control.activeFocus ? 2 : 1
        border.color: control.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
    }
    Label {
        id: caption
        anchors.centerIn: parent
        text: control.label
        font.weight: control.primary ? Font.DemiBold : Font.Normal
        color: control.primary ? theme.tokens.colors.onAccent : theme.tokens.colors.text
        Accessible.ignored: true
    }
}
