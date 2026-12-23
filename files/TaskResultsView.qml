import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Frame {
    id: viewport
    required property string accessibleLabel
    property string readingContext: ""
    property alias model: results.model
    property alias delegate: results.delegate
    readonly property alias view: results
    onReadingContextChanged: results.resetReadingAnchor()
    readonly property var scrollState: ({
        y: results.contentY - results.originY,
        atBeginning: results.atYBeginning,
        atEnd: results.atYEnd,
        focused: viewport.activeFocus
    })

    Layout.fillWidth: true
    Layout.fillHeight: true
    padding: 2
    focusPolicy: results.count > 0 ? Qt.TabFocus : Qt.NoFocus
    Accessible.role: Accessible.List
    Accessible.name: accessibleLabel

    background: Rectangle {
        color: "transparent"
        border.color: theme.tokens.colors.focus
        border.width: viewport.activeFocus ? 2 : 0
    }
    Keys.onPressed: event => {
        if (!activeFocus || event.modifiers !== Qt.NoModifier) return
        const page = Math.max(32, results.height - 32)
        switch (event.key) {
        case Qt.Key_Up: results.scrollBy(-32); break
        case Qt.Key_Down: results.scrollBy(32); break
        case Qt.Key_PageUp: results.scrollBy(-page); break
        case Qt.Key_PageDown: results.scrollBy(page); break
        case Qt.Key_Home: results.cancelFlick(); results.positionViewAtBeginning(); break
        case Qt.Key_End: results.cancelFlick(); results.positionViewAtEnd(); break
        default: return
        }
        event.accepted = true
    }
    contentItem: ListView {
        id: results
        clip: true
        spacing: 8
        keyNavigationEnabled: false

        property real readingWidth: 0
        property var readingAnchor: null
        property bool reflowing: false

        function readingPosition() {
            if (!count || width <= 0 || height <= 0) return null
            const x = contentX + Math.min(1, width / 2)
            const y = Math.max(contentY, originY)
            let index = indexAt(x, y)
            if (index < 0) index = indexAt(x, y + spacing)
            const item = itemAtIndex(index)
            if (!item || !item.height) return null
            return { index: index, id: item.modelData.id, position: item.modelData.position, height: item.height,
                     inset: Math.max(0, y - item.y), atEnd: atYEnd && !atYBeginning }
        }
        function rememberReadingAnchor() {
            if (!viewport.readingContext || reflowing || width !== readingWidth) return
            const current = readingPosition()
            if (current) readingAnchor = current
        }
        function resetReadingAnchor() {
            readingAnchor = null
            readingWidth = width
            reflowing = false
            Qt.callLater(rememberReadingAnchor)
        }
        function restoreReadingAnchor() {
            if (!reflowing) return
            const anchor = readingAnchor
            const index = anchor ? model.findIndex(row => row.id === anchor.id) : -1
            if (index >= 0) {
                forceLayout()
                if (anchor.atEnd) {
                    positionViewAtEnd()
                } else {
                    positionViewAtIndex(index, ListView.Beginning)
                    forceLayout()
                    const item = itemAtIndex(index)
                    if (item) scrollBy(item.height * anchor.inset / anchor.height)
                }
            }
            readingWidth = width
            reflowing = false
            rememberReadingAnchor()
        }
        onWidthChanged: {
            if (!viewport.readingContext) return
            reflowing = true
            cancelFlick()
            Qt.callLater(restoreReadingAnchor)
        }
        onContentYChanged: rememberReadingAnchor()
        onMovementEnded: rememberReadingAnchor()

        function scrollBy(amount) {
            cancelFlick()
            const end = originY + Math.max(0, contentHeight - height)
            contentY = Math.max(originY, Math.min(contentY + amount, end))
        }
        ScrollBar.vertical: ScrollBar {}
    }
}
