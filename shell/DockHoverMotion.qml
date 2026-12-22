import QtQuick

QtObject {
    id: motion
    required property real targetValue
    required property int duration
    property bool animated: true
    property real value: 0
    property real remaining: 0
    property bool ready: false

    function retarget() {
        if (!ready) return
        if (!animated || duration <= 0) {
            remaining = 0
            value = targetValue
        } else {
            remaining = duration / 2
        }
    }

    onTargetValueChanged: retarget()
    // An HD sweep can disable easing without changing a neighbor’s target.
    onDurationChanged: if (duration <= 0) retarget()
    onAnimatedChanged: retarget()
    Component.onCompleted: {
        value = targetValue
        ready = true
    }

    // Sample the latest pointer target once per frame. A burst of mouse
    // events must not restart the animation clock before it can advance.
    property FrameAnimation follow: FrameAnimation {
        running: motion.ready && motion.animated && motion.value !== motion.targetValue
        onTriggered: {
            const dt = frameTime * 1000
            if (dt >= motion.remaining) {
                motion.value = motion.targetValue
                return
            }
            const tail = 1 - dt / motion.remaining
            motion.remaining -= dt
            motion.value += (motion.targetValue - motion.value) * (1 - tail * tail * tail)
        }
    }
}
