import QtQuick

// Pixel deltas already describe the displacement, including any momentum
// supplied by the input device. Qt Wayland can label ordinary notches
// as touchpad events too, so use the angle only when pixels are absent.
WheelHandler {
    required property Flickable view
    target: null
    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
    onWheel: event => {
        const pixels = event.pixelDelta.x || event.pixelDelta.y
        const delta = pixels ? event.pixelDelta : event.angleDelta
        if (Math.abs(delta.y) <= Math.abs(delta.x)
                || event.modifiers !== Qt.NoModifier || event.buttons !== Qt.NoButton) {
            event.accepted = false
            return
        }
        const distance = pixels ? delta.y : delta.y * (48 / 120)
        const limit = view.originY + Math.max(0, view.contentHeight - view.height)
        view.cancelFlick()
        view.contentY = Math.max(view.originY, Math.min(limit, view.contentY - distance))
        event.accepted = true
    }
}
