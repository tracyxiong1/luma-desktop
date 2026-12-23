import QtQuick

Timer {
    id: jump
    required property bool available
    required property var modelGeneration
    required property var pick
    property string prefix: ""

    interval: 1000
    onTriggered: prefix = ""
    onAvailableChanged: if (!available) clear()
    onModelGenerationChanged: clear()

    function clear() {
        prefix = ""
        stop()
    }

    function extendWithSpace() {
        if (!available || !prefix || !pick(prefix + " ", true))
            return false
        prefix += " "
        restart()
        return true
    }

    function handleKey(event) {
        if (!available || (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)))
            return false
        // Shift changes the case of the next character, not the prefix.
        if (event.key === Qt.Key_Shift) return prefix !== ""
        if (event.key === Qt.Key_Space)
            return event.isAutoRepeat ? prefix !== "" : extendWithSpace()
        if (!event.text.trim())
            return false
        if (event.isAutoRepeat) return true
        const next = prefix + event.text
        if (pick(next, prefix !== ""))
            prefix = next
        else if (prefix.toLowerCase() === event.text.toLowerCase() && pick(event.text, false))
            prefix = event.text
        if (prefix)
            restart()
        return true
    }
}
