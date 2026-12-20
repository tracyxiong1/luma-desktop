import QtQuick
import QtQuick.Controls

Label {
    id: hint
    required property string shortcut
    property string fallback: ""
    readonly property bool compact: shortcut.startsWith("Super+") && shortcut.length > 6
    readonly property string symbol: compact ? "⌘ " + shortcut.slice(6) : shortcut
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
