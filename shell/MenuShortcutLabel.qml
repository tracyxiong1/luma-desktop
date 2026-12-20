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
        case "Left / Right": return prefix + " ← / →"
        case "Left": return prefix + " ←"
        case "Right": return prefix + " →"
        case "Up": return prefix + " ↑"
        case "Down": return prefix + " ↓"
        case "Return":
        case "Enter": return prefix + " ↵"
        default: return prefix + " " + key
        }
    }
    readonly property bool compact: symbol !== shortcut
    // In command lists, give single-character keys a common column so that
    // Ctrl+T and Ctrl+W place their modifiers at the same horizontal position.
    property bool alignKey: false
    readonly property bool splitKey: alignKey && compact && !pointer.hovered
        && /\u2009[A-Z0-9←→↑↓↵]$/.test(symbol)
    rightPadding: splitKey ? Math.ceil(keyWidth.advanceWidth) + 1 : 0
    TextMetrics {
        id: keyWidth
        font: hint.font
        text: "W"
    }
    Label {
        visible: hint.splitKey
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        width: Math.ceil(keyWidth.advanceWidth)
        horizontalAlignment: Text.AlignHCenter
        font: hint.font
        color: hint.color
        text: visible ? hint.symbol.slice(-1) : ""
        Accessible.ignored: true
    }
    // Keep the right edge fixed. The parent announces the Linux binding.
    text: splitKey ? symbol.slice(0, -2) : pointer.hovered && compact ? shortcut : symbol || fallback
    textFormat: Text.PlainText
    font.pixelSize: theme.tokens.font.body
    horizontalAlignment: Text.AlignRight
    Accessible.ignored: true
    HoverHandler {
        id: pointer
        enabled: hint.compact
    }
}
