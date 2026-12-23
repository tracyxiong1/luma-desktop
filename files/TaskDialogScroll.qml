import QtQuick
import QtQuick.Controls

Flickable {
    required property var hostWindow
    id: taskScroll
    required property Item body
    implicitWidth: body.implicitWidth
    implicitHeight: body.height
    contentWidth: width
    contentHeight: body.height
    clip: true
    boundsBehavior: Flickable.StopAtBounds
    flickableDirection: Flickable.VerticalFlick
    interactive: contentHeight > height
    activeFocusOnTab: interactive

    function scrollTo(offset) {
        contentY = Math.max(originY, Math.min(offset, originY + Math.max(0, contentHeight - height)))
    }
    function revealFocus() {
        const focus = hostWindow.activeFocusItem
        let ancestor = focus
        while (ancestor && ancestor !== body) ancestor = ancestor.parent
        if (!ancestor || !interactive) return
        const top = focus.mapToItem(taskScroll, 0, 0).y
        if (top < 0) scrollTo(contentY + top)
        else if (top + focus.height > height) scrollTo(contentY + top + focus.height - height)
    }
    onHeightChanged: Qt.callLater(revealFocus)
    onContentHeightChanged: Qt.callLater(revealFocus)
    Connections {
        target: taskScroll.hostWindow
        enabled: taskScroll.visible
        function onActiveFocusItemChanged() { Qt.callLater(taskScroll.revealFocus) }
    }
    Keys.onPressed: event => {
        if (hostWindow.activeFocusItem !== taskScroll || !interactive) return
        switch (event.key) {
        case Qt.Key_PageDown: scrollTo(contentY + height); break
        case Qt.Key_PageUp: scrollTo(contentY - height); break
        case Qt.Key_Down: scrollTo(contentY + 24); break
        case Qt.Key_Up: scrollTo(contentY - 24); break
        default: return
        }
        event.accepted = true
    }
    ScrollBar.vertical: ScrollBar {}
}
