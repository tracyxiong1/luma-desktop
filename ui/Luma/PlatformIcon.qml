import QtQuick
import QtQuick.Window

Image {
    fillMode: Image.PreserveAspectFit
    // Qt Quick scales image-provider requests for the target window.
    // Plain local PNGs still need an explicit physical decode size.
    readonly property real decodeScale: source.toString().startsWith("image://") ? 1 : Screen.devicePixelRatio
    sourceSize: Qt.size(Math.max(1, Math.ceil(width * decodeScale)),
                        Math.max(1, Math.ceil(height * decodeScale)))
    Accessible.ignored: true
}
