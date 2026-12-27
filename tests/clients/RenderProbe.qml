import QtQuick
import QtQuick.Controls

ApplicationWindow {
    id: root
    visible: true
    width: 900
    height: 540
    title: "Luma Render Probe"
    color: "#f8f6f2"
    property int sequence: 0
    property bool continuousMotion: false
    property bool pointerLatency: false
    property bool releaseLatency: false
    onFrameSwapped: if (typeof probeTiming !== "undefined" && probeTiming) probeTiming.frame(sequence)
    Item {
        anchors.fill: parent
        focus: true
        Keys.onSpacePressed: event => {
            if (!event.isAutoRepeat) {
                if (typeof probeTiming !== "undefined" && probeTiming) probeTiming.key(root.sequence + 1);
                root.sequence += 1;
            }
            event.accepted = true;
        }
        Rectangle {
            x: 16; y: 12; width: 208; height: 32; color: "#808080"
            Row {
                x: 8; y: 6
                Repeater {
                    model: 16
                    Rectangle {
                        required property int index
                        width: 12; height: 20
                        color: ((root.sequence >> index) & 1) ? "white" : "black"
                    }
                }
            }
        }
        Text { x: 248; y: 18; text: "Native Qt / frame " + root.sequence; font.pixelSize: 18; color: "#252b34" }
        MouseArea {
            x: 640; y: 8; width: 244; height: 36
            onPressed: root.startSystemMove()
        }
        MouseArea {
            x: parent.width / 2; y: 52
            width: parent.width / 2; height: parent.height / 2 - y
            enabled: root.pointerLatency
            acceptedButtons: Qt.LeftButton
            function advancePointer() {
                if (typeof probeTiming !== "undefined" && probeTiming) probeTiming.pointer(root.sequence + 1);
                root.sequence += 1;
            }
            onPressed: {
                if (!root.releaseLatency) advancePointer()
                else if (probeTiming) probeTiming.physicalPress()
            }
            onClicked: if (root.releaseLatency) advancePointer()
        }
        Column {
            x: 24; y: 72; spacing: 14
            Repeater {
                model: [12, 14, 18, 24, 32]
                Row {
                    required property int modelData
                    spacing: 12
                    Text { text: "Aa 汉字 0123"; font.pixelSize: parent.modelData; color: "#202020" }
                    Text { text: "Red 红色"; font.pixelSize: parent.modelData; color: "#d60018" }
                    Text { text: "Blue 蓝色"; font.pixelSize: parent.modelData; color: "#003be0" }
                }
            }
            Text { text: "const pixel = (x, y) => x * 2 + y; // RGB → 4:2:0 / 4:4:4"; font.family: "monospace"; font.pixelSize: 14; color: "#2c3340" }
        }
        Row {
            x: 24; y: 348
            Repeater {
                model: 800
                Rectangle {
                    required property int index
                    width: 1; height: 32
                    color: index % 2 ? "#ff0000" : "#0000ff"
                }
            }
        }
        Rectangle {
            x: 24; y: 402; width: 852; height: 112; color: "#dce2e8"
            clip: true
            Rectangle {
                visible: root.continuousMotion
                y: 1; width: 56; height: 108
                color: "#a94826"
                NumberAnimation on x {
                    from: 0; to: 796; duration: 2700; loops: Animation.Infinite
                    running: root.continuousMotion
                }
            }
            Rectangle {
                x: (root.sequence * 23) % 720; y: 10; width: 128; height: 92
                radius: 16; color: "#2859d9"
                Text { anchors.centerIn: parent; text: root.sequence; font.pixelSize: 32; color: "white" }
            }
        }
    }
}
