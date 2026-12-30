import QtQuick
import QtQuick.Controls
import "../ui/Luma" as Luma

// The owning popup names this exact control in its settingsActionItem.
Luma.ActionButton {
    id: button
    required property var bridge
    required property var popup
    required property string launchDesktopAction
    readonly property string launchTarget: "org.luma.Settings.desktop"
    readonly property string launchOwnerKey: "settings:" + launchDesktopAction
    readonly property string launchFingerprint: bridge.directory.settingsActions[launchDesktopAction] || ""
    readonly property bool available: bridge.directory.ready && launchFingerprint.length > 0
    property string pressHandle: ""
    property int pressKey: 0
    property string pending: ""
    signal launched()
    signal rejected()
    enabled: available

    function cancelPress() {
        if (pressHandle.length) bridge.cancelLaunchAction(pressHandle)
        pressHandle = ""
        pressKey = 0
    }
    function invalidate() {
        if (!bridge) return
        cancelPress()
        pending = ""
        bridge.invalidateLaunchItem(button)
    }
    function begin(key) {
        if (pending.length || !enabled || !available || !popup.opened) return
        cancelPress()
        pressKey = key
        pressHandle = bridge.beginLaunchActivation(popup, button, launchTarget, bridge.captureInput())
        if (!pressHandle.length) rejected()
    }
    function finish(key) {
        if (!pressHandle.length || key !== pressKey) return
        const handle = pressHandle
        pressHandle = ""
        pressKey = 0
        pending = bridge.completeLaunchActivation(handle, bridge.captureInput())
        if (!pending.length) rejected()
    }
    onPressed: {
        forceActiveFocus(Qt.MouseFocusReason)
        begin(0)
    }
    onClicked: finish(0)
    onCanceled: cancelPress()
    onActiveFocusChanged: if (!activeFocus) cancelPress()
    onLaunchFingerprintChanged: invalidate()
    onLaunchOwnerKeyChanged: invalidate()
    onEnabledChanged: if (!enabled) invalidate()
    onVisibleChanged: if (!visible) invalidate()
    Component.onDestruction: invalidate()
    Connections {
        target: button.popup
        function onAboutToHide() { button.invalidate() }
    }
    Connections {
        target: button.bridge
        function onLaunchActionFinished(actionId, accepted, reason) {
            if (button.pending !== actionId) return
            button.pending = ""
            // The authoritative owner closes the exact original popup.
            if (accepted) button.launched()
            else button.rejected()
        }
    }
    Accessible.onPressAction: {
        if (!enabled || !available || !popup.opened || pending.length) return
        cancelPress()
        pending = bridge.launchAccessible(popup, button, launchTarget)
        if (!pending.length) rejected()
    }
    Keys.priority: Keys.BeforeItem
    Keys.onPressed: event => {
        if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
            event.accepted = true
            if (!event.isAutoRepeat) begin(event.key)
        }
    }
    Keys.onReleased: event => {
        if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
            event.accepted = true
            if (!event.isAutoRepeat) finish(event.key)
        }
    }
}
