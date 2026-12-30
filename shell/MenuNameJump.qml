import QtQuick
import "../ui/Luma" as Luma

Luma.NameJump {
    id: jump
    required property var choices
    required property var current
    required property var label
    property bool matchWords: false
    signal matched(var entry)

    // A hidden header, pointer handoff or model refresh can move focus
    // without a key. NameJump sets the new prefix after a successful pick.
    onCurrentChanged: clear()

    function matches(entry, query) {
        const title = label(entry).toLocaleLowerCase()
        return title.startsWith(query) || (matchWords && title.includes(" " + query))
    }

    // Resolve the enabled entries on each key. A popup can lose rows while
    // still open, and the panel can fold headers away during a resize.
    pick: (prefix, includeCurrent) => {
        const items = jump.choices()
        const index = items.indexOf(jump.current)
        const start = index < 0 ? 0 : includeCurrent ? index : index + 1
        const query = prefix.toLocaleLowerCase()
        for (let offset = 0; offset < items.length; ++offset) {
            const entry = items[(start + offset) % items.length]
            if (jump.matches(entry, query)) {
                jump.matched(entry)
                return true
            }
        }
        return false
    }

    function handleTyping(event) {
        if (prefix && (!choices().includes(current) || !matches(current, prefix.toLocaleLowerCase())))
            clear()
        // Space confirms the highlighted item. Escape and other control
        // characters must reach the popup even when Qt supplies event.text.
        if (event.key !== Qt.Key_Space && !/[\x00-\x1f\x7f-\x9f]/.test(event.text)
                && handleKey(event)) return true
        clear()
        return false
    }
}
