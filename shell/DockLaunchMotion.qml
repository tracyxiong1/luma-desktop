import QtQuick

QtObject {
    id: motion
    required property bool starting
    required property bool enabled
    required property real peak
    property real lift: 0
    property bool ready: false
    readonly property bool moving: bounce.running || landing.running

    function updateLaunch() {
        if (!ready || !enabled) return
        bounce.stop()
        landing.stop()
        if (starting) {
            bounce.start()
        } else if (lift > 0) {
            // The app is ready or failed. Finish from the displayed height.
            landing.start()
        }
    }
    onStartingChanged: updateLaunch()
    onEnabledChanged: {
        if (ready && !enabled) {
            bounce.stop()
            landing.stop()
            lift = 0
        }
    }
    Component.onCompleted: {
        ready = true
        updateLaunch()
    }

    readonly property NumberAnimation landing: NumberAnimation {
        target: motion
        property: "lift"
        to: 0
        duration: 120
        easing.type: Easing.OutQuad
    }
    readonly property SequentialAnimation bounce: SequentialAnimation {
        // Bound the feedback even if a launcher never reports completion.
        loops: 6
        NumberAnimation { target: motion; property: "lift"; to: motion.peak
            duration: 220; easing.type: Easing.OutQuad }
        NumberAnimation { target: motion; property: "lift"; to: 0
            duration: 200; easing.type: Easing.InQuad }
        NumberAnimation { target: motion; property: "lift"; to: motion.peak * 0.4
            duration: 135; easing.type: Easing.OutQuad }
        NumberAnimation { target: motion; property: "lift"; to: 0
            duration: 130; easing.type: Easing.InQuad }
        PauseAnimation { duration: 265 }
    }
}
