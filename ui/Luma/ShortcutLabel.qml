import QtQuick
import QtQuick.Controls

Label {
    id: hint
    required property string shortcut
    property string fallback: ""
    property bool expandOnHover: false
    readonly property string symbol: {
        // Display modifiers in menu order regardless of the order exported
        // by the application. Keep the original binding for hover and speech.
        const plus = shortcut.endsWith("++")
        const keys = (plus ? shortcut.slice(0, -1) : shortcut).split("+")
        const key = keys.pop() || (plus ? "+" : "")
        if (!key || !keys.length) return shortcut
        let prefix = ""
        for (const [modifier, glyph] of [["Ctrl", "⌃"], ["Alt", "⌥"], ["Shift", "⇧"], ["Super", "⌘"]]) {
            if (keys.includes(modifier)) prefix += glyph
        }
        if (prefix.length !== keys.length) return shortcut
        switch (key) {
        case "Left / Right": return prefix + " ← / →"
        case "Left": return prefix + " ←"
        case "Right": return prefix + " →"
        case "Up": return prefix + " ↑"
        case "Down": return prefix + " ↓"
        case "Backspace": return prefix + " ⌫"
        case "Delete": return prefix + " ⌦"
        case "Escape": return prefix + " ⎋"
        case "Tab": return prefix + " ⇥"
        case "Home": return prefix + " ↖"
        case "End": return prefix + " ↘"
        case "Return":
        case "Enter": return prefix + " ↵"
        default: return prefix + " " + key
        }
    }
    readonly property bool compact: symbol !== shortcut
    // In command lists, give single-character keys a common column so that
    // Ctrl+T and Ctrl+W place their modifiers at the same horizontal position.
    property bool alignKey: false
    // Spaces mixes letter bindings with function keys up to F12.
    property bool functionKeyColumn: false
    readonly property string finalKey: symbol.slice(symbol.lastIndexOf("\u2009") + 1)
    readonly property bool splitKey: alignKey && compact && !pointer.hovered
        && (/^[A-Z0-9←→↑↓↵↖↘⌫⌦⎋⇥+=\/-]$/.test(finalKey)
            || (functionKeyColumn && /^F[0-9]{1,2}$/.test(finalKey)))
    // Keep Control on the key's center line across fonts and locales.
    readonly property bool leadingControl: splitKey && symbol.startsWith("⌃")
    leftPadding: leadingControl ? controlMark.implicitWidth : 0
    SubmenuChevron {
        id: controlMark
        visible: hint.leadingControl
        anchors.left: parent.left
        anchors.leftMargin: 1
        anchors.verticalCenter: parent.verticalCenter
        rotation: -90
        scale: 0.8
        ink: hint.color
    }
    rightPadding: splitKey ? Math.ceil(keyWidth.advanceWidth) + 1 : 0
    TextMetrics {
        id: keyWidth
        font: hint.font
        text: hint.functionKeyColumn ? "F10" : "W"
    }
    Label {
        visible: hint.splitKey
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        width: Math.ceil(keyWidth.advanceWidth)
        horizontalAlignment: Text.AlignHCenter
        font: hint.font
        color: hint.color
        text: visible ? hint.finalKey : ""
        Accessible.ignored: true
    }
    // Keep the right edge fixed. The parent announces the Linux binding.
    text: splitKey ? symbol.slice(leadingControl ? 1 : 0, -finalKey.length - 1) : pointer.hovered && compact ? shortcut : symbol || fallback
    textFormat: Text.PlainText
    horizontalAlignment: Text.AlignRight
    Accessible.ignored: true
    HoverHandler {
        id: pointer
        enabled: hint.expandOnHover && hint.compact
    }
}
