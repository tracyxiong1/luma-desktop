import QtQuick
import QtQuick.Controls

// Keep the native indicator's layout and accessibility role in both modes.
BusyIndicator {
    id: indicator
    required property bool busy
    required property bool reduceMotion
    visible: busy
    running: busy && !reduceMotion
    // Imagine's opacity animator can keep painting even when visible is
    // false. Remove only the native artwork from the frame during its fade.
    Binding {
        target: indicator.contentItem
        property: "scale"
        value: 0
        when: indicator.reduceMotion
    }

    // Basic's 48 px spinner needs at least 24 px to paint distinct frames.
    // Use the compact control's padding without changing its implicit size.
    Binding {
        target: indicator.contentItem
        property: "anchors.fill"
        value: indicator
        when: indicator.implicitContentWidth >= 48 && indicator.availableWidth < 24
    }

    Repeater {
        model: indicator.visible && indicator.reduceMotion ? 8 : 0
        delegate: Item {
            required property int index
            anchors.centerIn: parent
            width: Math.min(indicator.contentItem.width, indicator.contentItem.height)
            height: width
            rotation: index * 45
            Accessible.ignored: true
            Rectangle {
                anchors.horizontalCenter: parent.horizontalCenter
                width: Math.round(parent.width / 10)
                height: Math.round(parent.width / 4)
                radius: width / 2
                color: indicator.palette.text
            }
        }
    }
}
