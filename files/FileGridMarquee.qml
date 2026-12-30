import QtQuick
import QtQuick.Controls

MouseArea {
    id: marquee
    required property GridView view
    required property ScrollBar scrollBar
    required property int columns
    required property int gutter
    required property int generation
    required property string selectionRevision
    required property var selectionModifiers
    required property int dragDistance
    required property color accent

    acceptedButtons: Qt.LeftButton
    preventStealing: true

    property bool armed: false
    property bool selecting: false
    property point pressPoint
    property point start
    property point pointer
    property int pressModifiers: Qt.NoModifier
    property int pressGeneration: -1
    property string pressRevision: ""
    readonly property bool extend: (pressModifiers & Qt.ShiftModifier) !== 0
    readonly property bool toggle: !extend && (pressModifiers & Qt.ControlModifier) !== 0
    readonly property real edge: Math.min(28, height / 4)
    readonly property real minimumY: view.originY
    readonly property real maximumY: minimumY + Math.max(0, view.contentHeight - view.height)
    readonly property rect region: {
        const x = view.contentX + Math.max(0, Math.min(pointer.x, width))
        const y = view.contentY + Math.max(0, Math.min(pointer.y, height))
        return Qt.rect(Math.min(start.x, x), Math.min(start.y, y), Math.abs(start.x - x), Math.abs(start.y - y))
    }

    signal backgroundPressed()
    signal backgroundClicked()
    signal committed(int originalGeneration, string revision, var indices, int lead, int modifiers)

    function cancel() {
        selecting = false
        armed = false
    }
    onCanceled: cancel()
    onEnabledChanged: if (!enabled) cancel()
    onGenerationChanged: cancel()
    onSelectionRevisionChanged: cancel()
    onWidthChanged: cancel()
    onHeightChanged: cancel()
    onColumnsChanged: cancel()

    function hits(index) {
        const column = index % columns
        const left = view.effectiveLayoutDirection === Qt.RightToLeft
            ? width - (column + 1) * view.cellWidth : column * view.cellWidth
        const top = view.originY + Math.floor(index / columns) * view.cellHeight
        return region.x < left + view.cellWidth - gutter && region.x + region.width > left
            && region.y < top + view.cellHeight - gutter && region.y + region.height > top
    }

    function preview(index, selected) {
        if (!selecting) return selected
        const inside = hits(index)
        if (extend) return selected || inside
        if (toggle) return selected !== inside
        return inside
    }

    function indicesInRegion() {
        const firstRow = Math.max(0, Math.floor((region.y - view.originY) / view.cellHeight))
        const lastRow = Math.floor((region.y + region.height - view.originY) / view.cellHeight)
        const end = Math.min(view.count, (lastRow + 1) * columns)
        const indices = []
        for (let index = firstRow * columns; index < end; ++index) {
            if (hits(index)) indices.push(index)
        }
        return indices
    }

    onPressed: mouse => {
        const point = Qt.point(mouse.x, mouse.y)
        const barPoint = scrollBar.mapFromItem(marquee, point)
        const contentPoint = view.contentItem.mapFromItem(marquee, point)
        const item = view.itemAtIndex(view.indexAt(contentPoint.x, contentPoint.y))
        if (mouse.source !== Qt.MouseEventNotSynthesized || (item && item.contains(item.mapFromItem(marquee, point)))
                || (scrollBar.visible && scrollBar.size < 1 && scrollBar.contains(barPoint))) {
            mouse.accepted = false
            return
        }
        view.cancelFlick()
        pressPoint = point
        pointer = point
        start = view.contentItem.mapFromItem(marquee, point)
        pressModifiers = selectionModifiers(mouse.modifiers)
        pressGeneration = generation
        pressRevision = selectionRevision
        armed = true
        backgroundPressed()
    }
    onPositionChanged: mouse => {
        if (!armed) return
        pointer = Qt.point(mouse.x, mouse.y)
        if (!selecting && Math.abs(pointer.x - pressPoint.x) + Math.abs(pointer.y - pressPoint.y) >= dragDistance)
            selecting = true
    }
    onReleased: mouse => {
        if (selecting && generation === pressGeneration && selectionRevision === pressRevision) {
            pointer = Qt.point(mouse.x, mouse.y)
            const indices = indicesInRegion()
            const downward = view.contentY + Math.max(0, Math.min(pointer.y, height)) >= start.y
            const lead = indices.length ? indices[downward ? indices.length - 1 : 0] : -1
            cancel()
            committed(pressGeneration, pressRevision, indices, lead, pressModifiers)
        } else {
            const clicked = armed && pressModifiers === Qt.NoModifier && mouse.modifiers === Qt.NoModifier
            cancel()
            if (clicked) backgroundClicked()
        }
    }

    Timer {
        interval: 16
        repeat: true
        running: marquee.selecting && ((marquee.pointer.y < marquee.edge && view.contentY > marquee.minimumY)
            || (marquee.pointer.y > marquee.height - marquee.edge && view.contentY < marquee.maximumY))
        onTriggered: {
            const y = marquee.pointer.y
            const distance = y < marquee.edge ? y - marquee.edge : y - (marquee.height - marquee.edge)
            const delta = Math.max(-18, Math.min(18, distance / 2))
            view.contentY = Math.max(marquee.minimumY, Math.min(marquee.maximumY, view.contentY + delta))
        }
    }

    Rectangle {
        visible: marquee.selecting
        x: marquee.region.x - view.contentX
        y: marquee.region.y - view.contentY
        width: marquee.region.width
        height: marquee.region.height
        color: Qt.rgba(marquee.accent.r, marquee.accent.g, marquee.accent.b, 0.16)
        border.color: marquee.accent
        border.width: 1
    }
}
