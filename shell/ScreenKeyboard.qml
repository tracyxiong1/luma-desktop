import QtQuick
import QtQuick.Window

Window {
    id: keyboard
    required property var bridge
    readonly property var layout: bridge.screenKeyboard
    readonly property bool expanded: layout.expanded === true
    title: "Luma Screen Keyboard"
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    visible: bridge.ready && layout.visible === true && !!layout.size
    width: layout.size ? layout.size[0] : 116
    height: layout.size ? layout.size[1] : 40
    color: theme.tokens.colors.transparent

    Rectangle {
        anchors.fill: parent
        radius: keyboard.expanded ? 14 : 10
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
    }
    Text {
        anchors.centerIn: parent
        visible: !keyboard.expanded
        color: theme.tokens.colors.text
        text: qsTr("Keyboard")
        font: theme.uiFont
    }
    Repeater {
        model: keyboard.expanded ? keyboard.layout.keys || [] : []
        delegate: Item {
            required property var modelData
            x: modelData.x * keyboard.width / keyboard.layout.columns
            y: modelData.row * keyboard.height / keyboard.layout.rows
            width: modelData.span * keyboard.width / keyboard.layout.columns
            height: keyboard.height / keyboard.layout.rows

            Rectangle {
                anchors.fill: parent
                anchors.margins: 3
                radius: 7
                color: modelData.latched ? theme.tokens.colors.selection : theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
                opacity: modelData.enabled ? 1.0 : 0.58
                Text {
                    anchors.centerIn: parent
                    width: Math.max(0, parent.width - 6)
                    horizontalAlignment: Text.AlignHCenter
                    elide: Text.ElideRight
                    color: theme.tokens.colors.text
                    text: modelData.label
                    font: theme.uiFont
                }
            }
        }
    }
}
