import QtQuick

Image {
    property string placement: "fill"
    readonly property color backdrop: "#1a1a1a"

    clip: true
    fillMode: placement === "fit" ? Image.PreserveAspectFit
            : placement === "stretch" ? Image.Stretch : Image.PreserveAspectCrop
}
