import QtQuick

QtObject {
    id: load
    property var motionWindows: []

    property Component workloadWindow: Component {
        Window {
            id: panel
            width: 220
            height: 180
            visible: true
            color: "#e8ebf1"
            property int sequence: 0
            property int lastSwap: 0
            onFrameSwapped: lastSwap = sequence

            Rectangle {
                width: parent.width
                height: 32
                color: "#26364c"
                Text {
                    anchors.centerIn: parent
                    text: panel.title
                    color: "white"
                }
                MouseArea {
                    anchors.fill: parent
                    onPressed: panel.startSystemMove()
                }
            }

            Rectangle {
                x: 10; y: 46; width: 20; height: 20
                color: ["#ce2222", "#1f9e41", "#2841c6", "#ca8120"][Math.floor(panel.sequence / 8) % 4]
            }

            Rectangle {
                x: 10 + ((panel.sequence * 7) % 132)
                y: 96; width: 64; height: 46
                radius: 5
                color: "#334d73"
            }
        }
    }

    Component.onCompleted: {
        motionWindows = [
            workloadWindow.createObject(load, {title: "Latency load motion A"}),
            workloadWindow.createObject(load, {title: "Latency load motion B"})
        ]
        workloadWindow.createObject(this, {title: "Latency load static"})
    }
}
