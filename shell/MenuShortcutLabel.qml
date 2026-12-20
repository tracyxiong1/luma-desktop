import QtQuick
import QtQuick.Controls

Label {
    id: hint
    required property string shortcut
    property string fallback: ""
    readonly property string symbol: {
        const keys = shortcut.split("+")
        const key = keys.pop()
        if (!key || !keys.length) return shortcut
        let prefix = ""
        for (const modifier of keys) {
            switch (modifier) {
            case "Super": prefix += "⌘"; break
            case "Ctrl": prefix += "⌃"; break
            case "Shift": prefix += "⇧"; break
            case "Alt": prefix += "⌥"; break
            default: return shortcut
            }
        }
        switch (key) {
        case "Left": return prefix + " ←"
        case "Right": return prefix + " →"
        case "Up": return prefix + " ↑"
        case "Down": return prefix + " ↓"
        case "Enter": return prefix + " ↵"
        default: return prefix + " " + key
        }
    }
    readonly property bool compact: symbol !== shortcut
    // Keep the right edge fixed. The parent announces the Linux binding.
    text: pointer.hovered && compact ? shortcut : symbol || fallback
    textFormat: Text.PlainText
    font.pixelSize: theme.tokens.font.body
    horizontalAlignment: Text.AlignRight
    Accessible.ignored: true
    HoverHandler {
        id: pointer
        enabled: hint.compact
    }
}
