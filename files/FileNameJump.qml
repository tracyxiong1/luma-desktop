import QtQuick

Timer {
    id: jump
    required property bool available
    required property int modelGeneration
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

    function handleKey(event) {
        if (!available || !event.text.trim()
                || (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)))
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
