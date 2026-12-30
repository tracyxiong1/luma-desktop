import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property bool watching: visible && settingsWindow.active
    readonly property var sound: soundOutput.view
    onWatchingChanged: soundOutput.watch(watching)
    Component.onCompleted: soundOutput.watch(watching)
    clip: true
    contentWidth: availableWidth
    onHeightChanged: if (visible) Qt.callLater(settingsWindow.revealFocusedControl)
    onContentHeightChanged: if (visible) Qt.callLater(settingsWindow.revealFocusedControl)

    function outputControls() {
        const devices = []
        for (let index = 0; index < outputs.count; ++index) {
            const row = outputs.itemAt(index)
            if (row) devices.push(row)
        }
        return devices
    }

    function focusControls() {
        return [...outputControls(), volume, mute]
    }

    function diagnostics() {
        const devices = outputControls().map(row => ({name: row.modelData.name, box: settingsWindow.box(row)}))
        return {watching: watching, state: sound, devices: devices,
            slider: settingsWindow.box(volume), mute: settingsWindow.box(mute),
            dragging: track.currentGesture, status: outputStatus.text}
    }

    component SoundButton: Button {
        id: button
        required property string targetRevision
        signal apply(bool accessible)
        property string heldRevision: ""
        onPressed: heldRevision = displays.audioInput() ? targetRevision : ""
        onCanceled: heldRevision = ""
        onClicked: {
            const revision = heldRevision
            heldRevision = ""
            if (revision.length && revision === targetRevision) apply(false)
        }
        Accessible.onPressAction: if (enabled && visible) apply(true)
        Accessible.pressed: pressed
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.panel
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Sound")
            visible: settingsWindow.compactNavigation
            font.pixelSize: theme.tokens.font.page
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Pane {
            visible: root.sound.available || root.sound.count > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            padding: theme.tokens.space.section
            background: Rectangle {
                color: theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
                radius: theme.tokens.radius.large
            }
            ColumnLayout {
                width: parent.width
                spacing: theme.tokens.space.md
                Label {
                    text: qsTr("Output device")
                    font.bold: true
                    Accessible.role: Accessible.Heading
                }
                Repeater {
                    id: outputs
                    model: soundOutput.deviceList
                    delegate: SoundButton {
                        id: device
                        required property var modelData
                        Layout.fillWidth: true
                        targetRevision: root.sound.selectionRevision
                        checked: root.sound.selected === modelData.target
                        text: checked ? qsTr("%1 · Default").arg(modelData.name) : modelData.name
                        Accessible.name: modelData.name
                        Accessible.role: Accessible.RadioButton
                        Accessible.checkable: true
                        Accessible.checked: checked
                        onApply: accessible => soundOutput.selectOutput(root.settingsWindow, modelData.target, accessible)
                        contentItem: Label {
                            text: device.text
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            horizontalAlignment: Text.AlignHCenter
                        }
                    }
                }
                Label {
                    visible: root.sound.available
                    text: qsTr("Output volume")
                    font.bold: true
                    Accessible.labelFor: volume
                }
                RowLayout {
                    Layout.fillWidth: true
                    visible: root.sound.available
                    Slider {
                        id: volume
                        Layout.fillWidth: true
                        Layout.minimumHeight: mute.implicitHeight
                        from: 0
                        to: 100
                        value: track.currentGesture ? track.preview : Math.min(to, root.sound.volume)
                        Accessible.name: qsTr("Output volume")
                        Accessible.onIncreaseAction: change(5, true)
                        Accessible.onDecreaseAction: change(-5, true)
                        function change(delta, accessible) {
                            setPercent(root.sound.volume + delta, accessible)
                        }
                        function setPercent(percent, accessible) {
                            soundOutput.setVolume(root.settingsWindow, Math.round(Math.max(from, Math.min(to, percent))), accessible)
                        }
                        Keys.onLeftPressed: change(-5, false)
                        Keys.onRightPressed: change(5, false)
                        Keys.onDownPressed: change(-5, false)
                        Keys.onUpPressed: change(5, false)
                        Keys.onPressed: event => {
                            if (event.key !== Qt.Key_Home && event.key !== Qt.Key_End) return
                            event.accepted = true
                            setPercent(event.key === Qt.Key_Home ? from : to, false)
                        }
                        MouseArea {
                            id: track
                            anchors.fill: parent
                            preventStealing: true
                            property string heldRevision: ""
                            property real preview: 0
                            readonly property bool currentGesture: heldRevision.length > 0 && heldRevision === root.sound.revision
                            function percent(x) {
                                const handleWidth = volume.handle ? volume.handle.width : 0
                                const span = Math.max(1, width - volume.leftPadding - volume.rightPadding - handleWidth)
                                const position = 100 * (x - volume.leftPadding - handleWidth / 2) / span
                                return volume.mirrored ? 100 - position : position
                            }
                            onPressed: mouse => {
                                heldRevision = displays.audioInput() ? root.sound.revision : ""
                                preview = Math.max(0, Math.min(100, percent(mouse.x)))
                                volume.forceActiveFocus(Qt.MouseFocusReason)
                            }
                            onPositionChanged: mouse => {
                                if (currentGesture) preview = Math.max(0, Math.min(100, percent(mouse.x)))
                            }
                            onCanceled: heldRevision = ""
                            onReleased: mouse => {
                                const submit = currentGesture
                                heldRevision = ""
                                if (submit) volume.setPercent(percent(mouse.x), false)
                            }
                        }
                    }
                    Label {
                        text: qsTr("%1%").arg(root.sound.volume)
                        Accessible.name: qsTr("Output volume %1 percent").arg(root.sound.volume)
                    }
                    SoundButton {
                        id: mute
                        targetRevision: root.sound.revision
                        text: root.sound.muted ? qsTr("Unmute") : qsTr("Mute")
                        onApply: accessible => soundOutput.request(root.settingsWindow, "mute", accessible)
                    }
                }
            }
        }
        Label {
            id: outputStatus
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            visible: text.length > 0
            text: !root.sound.configured ? qsTr("Audio service is not configured for this session")
                : root.sound.changing ? qsTr("Updating audio…")
                : root.sound.error === "changed" ? qsTr("Audio output changed. Check its state and try again.")
                : root.sound.error === "write_failed" ? qsTr("Could not change audio. Try again.")
                : root.sound.error === "unavailable" ? qsTr("Audio service unavailable")
                : root.watching && root.sound.loading ? qsTr("Checking audio outputs…")
                : !root.sound.available && root.watching ? qsTr("No audio output") : ""
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            visible: root.settingsWindow.displayState.remote && !root.sound.configured
            text: qsTr("For sound in a new session, ask the host to start Luma with luma desktop --audio. Then choose “播放声音” (Play Sound) in the viewer toolbar.")
            wrapMode: Text.Wrap
            color: theme.tokens.colors.text
        }
    }
}
