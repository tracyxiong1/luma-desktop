import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Popup {
    id: controls
    required property var bridge
    required property var audio
    required property point parentPosition
    readonly property bool explicitPosition: true
    readonly property var sound: audio.view
    popupType: Popup.Window
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    focus: true
    width: Math.min(360, bridge.outputWidth - 24)
    padding: theme.tokens.space.lg
    Component.onCompleted: bridge.registerPopup(controls)

    function openPair(press, release) {
        if (bridge.beginPopupInput(controls, 0, press, release)) open()
    }
    function openKey() {
        if (bridge.beginPopupInput(controls, 1, bridge.capturePopupInput(), "")) open()
    }
    function openAccessible() {
        if (bridge.beginPopupAccessible(controls)) open()
    }
    onOpened: {
        contentItem.forceActiveFocus()
        audio.watch(true)
    }
    onClosed: audio.watch(false)

    component SoundButton: Button {
        id: button
        required property string operation
        property string revision: ""
        property string opening: ""
        Accessible.pressed: opening.length > 0
        onPressed: {
            opening = controls.bridge.captureInput() ? controls.bridge.windowMenuOpening(controls) : ""
            revision = controls.sound.revision
        }
        onCanceled: opening = ""
        onClicked: {
            const original = opening
            opening = ""
            if (original.length && original === controls.bridge.windowMenuOpening(controls)
                    && revision === controls.sound.revision)
                controls.audio.request(controls, operation, false)
        }
        Accessible.onPressAction: {
            if (enabled) controls.audio.request(controls, operation, true)
        }
        background: Rectangle {
            radius: theme.tokens.radius.small
            color: button.down || button.visualFocus || button.hovered
                ? theme.tokens.colors.selection : theme.tokens.colors.header
            border.color: button.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Label {
            text: button.text
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            color: button.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
        }
    }

    background: Rectangle {
        radius: theme.tokens.radius.panel
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
    }
    contentItem: ColumnLayout {
        spacing: theme.tokens.space.sm
        Label {
            text: qsTr("Control Center")
            color: theme.tokens.colors.text
            font.pixelSize: theme.tokens.font.subtitle
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Label {
            text: qsTr("Sound output")
            color: theme.tokens.colors.text
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Label {
            Layout.fillWidth: true
            text: controls.sound.available ? controls.sound.name : !controls.sound.configured
                ? qsTr("Audio service is not configured for this session")
                : controls.sound.error === "unavailable" ? qsTr("Audio service unavailable") : qsTr("No audio output")
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        RowLayout {
            visible: controls.sound.available
            Layout.fillWidth: true
            SoundButton {
                text: "−"
                operation: "down"
                Accessible.name: qsTr("Decrease volume")
                enabled: controls.sound.volume > 0
            }
            Label {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                text: qsTr("%1%").arg(controls.sound.volume)
                Accessible.name: qsTr("Output volume %1 percent").arg(controls.sound.volume)
                color: theme.tokens.colors.text
            }
            SoundButton {
                text: "+"
                operation: "up"
                Accessible.name: qsTr("Increase volume")
                enabled: controls.sound.volume < 100
            }
            SoundButton {
                text: controls.sound.muted ? qsTr("Unmute") : qsTr("Mute")
                operation: "mute"
            }
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            text: controls.sound.error === "changed" ? qsTr("Audio output changed. Check its state and try again.")
                : controls.sound.error === "write_failed" ? qsTr("Could not change audio. Try again.") : ""
            color: theme.tokens.colors.errorStrong
            wrapMode: Text.WordWrap
            onTextChanged: if (text.length && controls.opened) Accessible.announce(text, Accessible.Polite)
        }
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: 1
            color: theme.tokens.colors.border
        }
        Label {
            text: qsTr("Displays")
            color: theme.tokens.colors.text
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Repeater {
            model: controls.bridge.panelDisplays
            Label {
                required property int index
                required property var modelData
                Layout.fillWidth: true
                text: qsTr("Display %1 · %2 × %3 · %4×")
                    .arg(index + 1).arg(modelData.width).arg(modelData.height).arg(modelData.scale)
                color: theme.tokens.colors.muted
                wrapMode: Text.WordWrap
            }
        }
    }
}
