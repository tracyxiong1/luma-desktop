import QtQuick

QtObject {
    id: motion
    required property real targetValue
    required property int duration
    property bool animated: true
    property real value: 0
    readonly property bool running: transition.running
    readonly property real startValue: transition.from
    property bool ready: false

    property NumberAnimation transition: NumberAnimation {
        target: motion
        property: "value"
        from: 0
        to: 0
        duration: motion.duration
        easing.type: Easing.OutCubic
    }

    function settle() {
        transition.stop()
        value = targetValue
    }

    onTargetValueChanged: {
        if (!ready) return
        if (!animated || value === targetValue) {
            settle()
            return
        }
        const displayed = value
        transition.stop()
        transition.from = displayed
        transition.to = targetValue
        transition.start()
    }
    onAnimatedChanged: if (ready) settle()
    Component.onCompleted: {
        settle()
        ready = true
    }
}
