import QtQuick

// The filled pane is the selected window, the outlined pane its companion.
Rectangle {
    id: frame
    required property string layoutKey
    required property color ink
    required property color fill
    readonly property var parts: layoutKey.split("_").slice(1)
    readonly property bool paired: layoutKey.startsWith("arrange_")
    width: 34
    height: 24
    radius: 4
    color: "transparent"
    border.color: ink
    Accessible.ignored: true
    Repeater {
        model: frame.paired ? 2 : frame.layoutKey.startsWith("tile_") ? 1 : 0
        delegate: Rectangle {
            required property int index
            readonly property var sides: frame.paired ? [frame.parts[index]] : frame.parts
            x: sides.includes("right") ? 18 : 3
            y: sides.includes("bottom") ? 13 : 3
            width: sides.includes("left") || sides.includes("right") ? 13 : 28
            height: sides.includes("top") || sides.includes("bottom") ? 8 : 18
            radius: 2
            color: index === 1 ? "transparent" : frame.fill
            border.width: index === 1 ? 1 : 0
            border.color: frame.ink
            Accessible.ignored: true
        }
    }
}
