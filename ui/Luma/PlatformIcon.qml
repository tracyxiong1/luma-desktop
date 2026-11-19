import QtQuick
import QtQuick.Window

Image {
    fillMode: Image.PreserveAspectFit
    sourceSize.width: Math.max(1, Math.ceil(width * Screen.devicePixelRatio))
    sourceSize.height: Math.max(1, Math.ceil(height * Screen.devicePixelRatio))
    Accessible.ignored: true
}
