import QtQuick
import QtQuick.Controls

Item {
    id: control
    required property string label
    property bool primary: false
    property int pressedKey: 0
    signal activated()
    implicitWidth: caption.implicitWidth + 26
    implicitHeight: 36
    activeFocusOnTab: true
    Accessible.role: Accessible.Button
    Accessible.name: label

    // A completed keyboard or pointer gesture makes this one-shot decision.
    onActiveFocusChanged: { if (!activeFocus) pressedKey = 0 }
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
        onTapped: control.activated()
    }
    Rectangle {
        anchors.fill: parent
        radius: 7
        color: control.primary
            ? ((tap.pressed || control.pressedKey) ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
            : ((tap.pressed || control.pressedKey) ? theme.tokens.colors.selection : theme.tokens.colors.surface)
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
