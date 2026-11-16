import QtQuick

QtObject {
    required property var bridge
    property string handle: ""
    function cancel() { if (handle.length) bridge.releasePopupCapture(handle); handle = "" }
    function begin() { cancel(); handle = bridge.capturePopupInput() }
    function take() { const original = handle; handle = ""; return original }
    Component.onDestruction: cancel()
}
