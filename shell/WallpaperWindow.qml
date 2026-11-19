import QtQuick
import QtQuick.Window

Window {
    id: backgroundWindow
    required property var bridge
    title: "Luma Desktop Background"
    transientParent: null
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    width: Math.max(1, bridge.outputWidth)
    height: Math.max(1, bridge.outputHeight)
    property bool imageAvailable: false
    visible: bridge.ready && imageAvailable
    color: "#1a1a1a"

    Image {
        id: image
        anchors.fill: parent
        source: wallpaper.source
        asynchronous: true
        cache: false
        retainWhileLoading: true
        fillMode: Image.PreserveAspectCrop
        onStatusChanged: {
            if (status === Image.Ready) backgroundWindow.imageAvailable = true
            else if (status === Image.Null || status === Image.Error) backgroundWindow.imageAvailable = false
        }
    }
}
