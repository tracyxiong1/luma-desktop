import QtQuick

Item {
    required property bool active
    property string message: ""
    visible: false
    Accessible.role: Accessible.Notification
    Accessible.focusable: false
    Accessible.name: message
    onActiveChanged: if (!active) reset()

    function reset() {
        visible = false
        message = ""
    }

    function announce(text) {
        visible = false
        message = text
        // Set the name before the accessibility bridge reports the item as showing.
        Qt.callLater(show)
    }

    function show() { visible = active && message.length > 0 }
}
