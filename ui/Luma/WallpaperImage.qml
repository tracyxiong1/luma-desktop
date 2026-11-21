import QtQuick

Image {
    id: wallpaper
    property url customSource
    property bool loadImage: true
    property string placement: "fill"
    readonly property color backdrop: "#1a1a1a"
    readonly property url defaultSource: Qt.resolvedUrl("../wallpapers/blue-hour.jpg")
    readonly property bool usingDefault: !customSource.toString() || customSource.toString() === failedSource.toString()
    property url failedSource

    clip: true
    source: !loadImage ? "" : usingDefault ? defaultSource : customSource
    cache: usingDefault
    fillMode: usingDefault || placement === "fill" ? Image.PreserveAspectCrop
            : placement === "stretch" ? Image.Stretch : Image.PreserveAspectFit
    onCustomSourceChanged: failedSource = ""

    Connections {
        target: wallpaper
        function onStatusChanged() {
            if (wallpaper.status === Image.Error && !wallpaper.usingDefault)
                wallpaper.failedSource = wallpaper.source
        }
    }
}
