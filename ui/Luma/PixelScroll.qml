import QtQuick

// Pixel deltas already describe the displacement, including any momentum
// supplied by the input device. Qt Wayland can label ordinary notches
// as touchpad events too, so use the angle only when pixels are absent.
WheelHandler {
    id: scroll
    required property Flickable view
    required property bool reduceMotion
    readonly property real bottom: view.originY + Math.max(0, view.contentHeight - view.height)
    readonly property real boundedY: Math.max(view.originY, Math.min(bottom, view.contentY))
    property real stretchLimit: 40
    // A trackpad can keep sending momentum long after reaching the edge.
    // Once saturated, let the return finish even during that tail.
    property Timer edgeTail: Timer { interval: 140 }
    // Fine momentum can approach the cap for seconds. Limit how long
    // outward samples can postpone the return, even below saturation.
    property Timer stretchWindow: Timer {
        interval: 112
        onTriggered: if (scroll.settle.running) scroll.edgeTail.restart()
    }
    // Keep the fractional stretch between events even when the grid
    // rounds contentY to a whole pixel. Rebase after external movement.
    property real lastEdge: 0
    property real lastPosition: 0
    property real lastStretch: 0
    // A high-resolution wheel can divide one notch across many events.
    // Carry only rounding error, never travel blocked by an edge.
    property real wheelRemainder: 0
    onActiveChanged: if (!active) wheelRemainder = 0
    // Keep one 40 ms wheel interval for the next sample. A touchpad
    // supplies its own momentum, so start easing out as soon as it stops.
    property Timer settle: Timer {
        interval: 52
        onTriggered: {
            if (scroll.reduceMotion || scroll.view.contentY !== scroll.lastPosition
                    || scroll.boundedY !== scroll.lastEdge) return
            const offset = scroll.view.contentY - scroll.boundedY
            if (!offset) return
            rebound.from = offset
            rebound.duration = 160 + Math.round(Math.abs(offset) * 2)
            rebound.start()
        }
    }
    // The wheel gesture can end before the last animation frame.
    // Keep row highlights suppressed while the content is still moving.
    readonly property bool scrolling: active || settle.running || rebound.running
    property real returningOffset: 0
    property NumberAnimation rebound: NumberAnimation {
        target: scroll
        property: "returningOffset"
        to: 0
        easing.type: Easing.OutQuad
    }
    onReturningOffsetChanged: {
        // A new model or keyboard navigation can move the view mid-return.
        if (view.contentY !== lastPosition || boundedY !== lastEdge) {
            rebound.stop()
            return
        }
        // Preserve the exact edge even when layout gives it a fractional
        // position. Whole-pixel translations keep text reusable while moving.
        view.contentY = lastEdge + Math.round(returningOffset)
        lastPosition = view.contentY
    }
    onReduceMotionChanged: {
        if (!reduceMotion || !view) return
        edgeTail.stop()
        stretchWindow.stop()
        rebound.stop()
        settle.stop()
        if (view.contentY !== boundedY) {
            view.cancelFlick()
            view.contentY = boundedY
        }
    }
    target: null
    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
    onWheel: event => {
        const pixels = event.pixelDelta.x || event.pixelDelta.y
        const delta = pixels ? event.pixelDelta : event.angleDelta
        if (Math.abs(delta.y) <= Math.abs(delta.x)
                || event.modifiers !== Qt.NoModifier || event.buttons !== Qt.NoButton) {
            wheelRemainder = 0
            event.accepted = false
            return
        }
        const carry = view.pixelAligned && view.contentY === lastPosition ? wheelRemainder : 0
        const distance = pixels ? delta.y : delta.y * (48 / 120) + carry
        if (edgeTail.running && pixels && boundedY === lastEdge && view.contentY === lastPosition
                && distance * lastStretch < 0) {
            edgeTail.restart()
            event.accepted = true
            return
        }
        edgeTail.stop()
        const continuing = settle.running && view.contentY === lastPosition && boundedY === lastEdge
        rebound.stop()
        settle.stop()
        view.cancelFlick()
        const edge = Math.max(view.originY, Math.min(bottom, boundedY - distance))
        const excess = boundedY - distance - edge
        let stretch = 0
        if (pixels && excess && !reduceMotion && stretchLimit > 0 && view.height > 0 && bottom > view.originY) {
            if (!continuing || excess * lastStretch <= 0) stretchWindow.restart()
            // Resist outward motion. A reversal immediately moves the list
            // back into its range without paying off the previous stretch.
            const cap = Math.min(stretchLimit, view.height / 6)
            // A reversal may cross the entire viewport's scroll range.
            const previous = continuing ? lastStretch : view.contentY - boundedY
            const prior = Math.max(0, Math.sign(excess) * previous)
            stretch = Math.sign(excess) * Math.min(cap,
                prior + Math.abs(excess) * 0.4 * Math.max(0, 1 - prior / cap))
            if (Math.abs(stretch) >= cap - 0.5) edgeTail.restart()
            settle.restart()
        }
        view.contentY = edge + Math.round(stretch)
        wheelRemainder = !pixels && view.pixelAligned && !excess ? view.contentY - edge : 0
        if (stretch || wheelRemainder) lastPosition = view.contentY
        if (stretch) {
            lastEdge = edge
            lastStretch = stretch
        }
        event.accepted = true
    }
}
