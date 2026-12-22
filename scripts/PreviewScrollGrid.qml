import QtQuick
import Luma 1.0 as Luma

// Keep both display backends on the same launcher-style workload.
Rectangle {
    width: 640
    height: 400
    color: "#edf1f8"
    signal scrolled(int offset)
    Rectangle { width: parent.width; height: 28; color: "#1030ff" }
    GridView {
        id: grid
        anchors.fill: parent
        anchors.topMargin: 28
        clip: true
        reuseItems: true
        cellWidth: Math.floor(width / 6)
        cellHeight: 96
        model: 600
        onContentYChanged: parent.scrolled(Math.round(contentY))
        Luma.PixelScroll { view: grid; reduceMotion: false }
        delegate: Item {
            required property int index
            width: grid.cellWidth
            height: grid.cellHeight
            readonly property var icons: ["files", "notes", "terminal", "settings", "launcher", "trash"]
            Image {
                anchors.horizontalCenter: parent.horizontalCenter
                y: 10
                width: 48
                height: 48
                sourceSize: Qt.size(48, 48)
                source: "../ui/icons/dock-" + parent.icons[(parent.index + Math.floor(parent.index / 6)) % 6] + ".png"
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                y: 64
                text: "Application " + parent.index
                font.pixelSize: 12
            }
        }
    }
}
