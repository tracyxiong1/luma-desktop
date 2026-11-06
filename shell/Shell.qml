import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    visible: desktop.ready
    width: 520
    height: 88
    title: "Luma"
    color: "transparent"
    Rectangle {
        anchors.fill: parent
        radius: 22
        color: "#e8edf4"
        border.color: "#c6d1e0"
        RowLayout {
            anchors.fill: parent
            anchors.margins: 16
            spacing: 16
            Rectangle {
                Layout.preferredWidth: 54
                Layout.preferredHeight: 54
                radius: 16
                color: "#5067da"
                Text { anchors.centerIn: parent; text: "L"; font.pixelSize: 32; color: "white" }
            }
            Label {
                text: desktop.connected ? "Luma" : "Connecting…"
                color: "#1f2c42"
                font.pixelSize: 20
                font.bold: true
            }
            Flickable {
                Layout.fillWidth: true
                Layout.fillHeight: true
                contentWidth: apps.width
                contentHeight: height
                clip: true
                Row {
                    id: apps
                    height: parent.height
                    spacing: 8
                    Repeater {
                        model: desktop.windows
                        Button {
                            required property var windowInfo
                            height: 54
                            width: 120
                            text: (windowInfo.minimized ? "↙ " : "") + (windowInfo.title || windowInfo.app_id || "Application")
                            Accessible.name: (windowInfo.minimized ? "Restore " : "Activate ") + (windowInfo.title || windowInfo.app_id || "Application")
                            highlighted: windowInfo.active
                            onClicked: desktop.activate(windowInfo.id)
                        }
                    }
                }
            }
        }
    }
}
