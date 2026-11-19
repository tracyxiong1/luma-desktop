import QtQuick
import QtQuick.Controls
import QtQuick.Window

Window {
    id: root
    required property var bridge
    title: "Luma Desktop Items"
    transientParent: null
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    width: Math.max(1, bridge.outputWidth)
    height: Math.max(1, bridge.outputHeight)
    color: "transparent"
    visible: bridge.ready && (items.count > 0 || status.visible)
    property string selected: ""

    function updateInputRegion() {
        desktopItems.setInputRegion(root, items.x, items.y, items.width, items.height)
        if (!root.visible) return
        const rows = []
        for (const child of items.contentItem.children) {
            if (child.objectName !== "desktop-item") continue
            const point = child.mapToItem(root.contentItem, 0, 0)
            if (point.y < items.y || point.y + child.height > items.y + items.height) continue
            rows.push({name: child.text, x: point.x, y: point.y, width: child.width, height: child.height})
        }
        bridge.recordDesktopItemsUi({rows: rows, count: items.count, selected: root.selected})
    }
    onVisibleChanged: {
        if (visible) Qt.callLater(updateInputRegion)
        else bridge.recordDesktopItemsUi({rows: [], count: 0})
    }
    onSelectedChanged: Qt.callLater(updateInputRegion)
    GridView {
        id: items
        anchors.right: parent.right
        anchors.rightMargin: 12
        y: 42
        cellWidth: 106
        cellHeight: 86
        readonly property int maxColumns: Math.max(1, Math.min(3, Math.floor((root.width - 24) / cellWidth)))
        readonly property int visibleRows: Math.max(1, Math.floor((root.height - y - 100) / cellHeight))
        readonly property int columns: Math.min(maxColumns, Math.ceil(count / visibleRows))
        width: Math.min(root.width, columns * cellWidth)
        height: Math.min(visibleRows, Math.ceil(count / Math.max(1, columns))) * cellHeight
        clip: true
        layoutDirection: Qt.RightToLeft
        boundsBehavior: Flickable.StopAtBounds
        model: desktopItems.rows
        onXChanged: Qt.callLater(root.updateInputRegion)
        onWidthChanged: Qt.callLater(root.updateInputRegion)
        onHeightChanged: Qt.callLater(root.updateInputRegion)
        onContentYChanged: Qt.callLater(root.updateInputRegion)
        onCountChanged: if (!count) root.selected = ""
        delegate: AbstractButton {
            id: item
            required property var modelData
            objectName: "desktop-item"
            width: items.cellWidth
            height: items.cellHeight
            focusPolicy: Qt.NoFocus
            topPadding: 9
            property bool doubleActivation: false
            text: modelData.name
            Accessible.name: text
            ToolTip.visible: hovered && label.truncated
            ToolTip.text: text
            onClicked: root.selected = modelData.uri
            onDoubleClicked: doubleActivation = true
            onReleased: {
                if (doubleActivation) desktopItems.open(modelData.uri, root.bridge.captureInput())
                doubleActivation = false
            }
            onCanceled: doubleActivation = false
            onTextChanged: Qt.callLater(root.updateInputRegion)
            Component.onCompleted: Qt.callLater(root.updateInputRegion)
            background: Rectangle {
                anchors.margins: 3
                radius: theme.tokens.radius.medium
                color: root.selected === item.modelData.uri ? theme.tokens.colors.selection
                       : item.hovered ? theme.tokens.colors.panel : "transparent"
            }
            contentItem: Column {
                spacing: 5
                Rectangle {
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: item.modelData.folder ? 34 : 25
                    height: 25
                    radius: 4
                    color: item.modelData.folder ? theme.tokens.colors.accent : theme.tokens.colors.surface
                    border.width: 1
                    border.color: theme.tokens.colors.border
                    Rectangle {
                        visible: item.modelData.folder
                        x: 3; y: -4; width: 15; height: 6; radius: 2
                        color: parent.color
                    }
                    Column {
                        visible: !item.modelData.folder
                        anchors.centerIn: parent
                        spacing: 3
                        Repeater {
                            model: 3
                            Rectangle { width: 12; height: 1; color: theme.tokens.colors.border }
                        }
                    }
                }
                Label {
                    id: label
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: parent.width - 6
                    horizontalAlignment: Text.AlignHCenter
                    padding: 3
                    elide: Text.ElideRight
                    text: item.text
                    textFormat: Text.PlainText
                    color: theme.tokens.colors.text
                    background: Rectangle { color: theme.tokens.colors.panel; radius: 3 }
                }
            }
        }
    }
    Label {
        id: status
        anchors.top: items.bottom
        anchors.right: items.right
        width: Math.min(300, root.width - 24)
        visible: text.length > 0
        text: desktopItems.message
        textFormat: Text.PlainText
        wrapMode: Text.WordWrap
        padding: 6
        color: theme.tokens.colors.text
        background: Rectangle { color: theme.tokens.colors.panel; radius: 4 }
    }
}
