import QtQuick

Rectangle {
    id: groupFace
    required property var appearance
    required property bool windowActive
    opacity: windowActive || appearance.highContrast ? 1 : 0.55
    height: 32
    radius: height / 2
    readonly property bool dark: appearance.scheme === "dark"
    border.color: appearance.highContrast ? appearance.tokens.colors.border : "transparent"
    color: appearance.highContrast ? appearance.tokens.colors.surface : dark ? "#36000000" : "#180c1931"
    // The lower pixel of the base remains visible as a contact shadow.
    // Keep the edge light directional so dark groups don't get a white outline.
    // The software scene graph clips rounded gradient rectangles in
    // whole pixels. Paint both gradients through antialiased arc paths.
    Canvas {
        anchors.fill: parent
        visible: !groupFace.appearance.highContrast
        antialiasing: true
        readonly property bool darkFace: groupFace.dark
        onDarkFaceChanged: requestPaint()
        onVisibleChanged: if (visible) requestPaint()
        onWidthChanged: requestPaint()
        onHeightChanged: requestPaint()
        onPaint: {
            const p = getContext("2d")
            p.reset()
            function capsule(inset, stops) {
                const h = height - 1 - inset * 2
                const r = Math.min(h, width - inset * 2) / 2
                if (r <= 0) return
                const y = inset + h / 2
                const gradient = p.createLinearGradient(0, inset, 0, inset + h)
                for (const stop of stops)
                    gradient.addColorStop(stop[0], stop[1])
                p.beginPath()
                p.arc(width - inset - r, y, r, -Math.PI / 2, Math.PI / 2)
                p.arc(inset + r, y, r, Math.PI / 2, 3 * Math.PI / 2)
                p.closePath()
                p.fillStyle = gradient
                p.fill()
            }
            capsule(0, [[0, darkFace ? "#45ffffff" : "#ffffff"],
                        [0.16, darkFace ? "#18ffffff" : "#b8ffffff"],
                        [0.78, darkFace ? "#0fffffff" : "#58ffffff"],
                        [1, darkFace ? "#22ffffff" : "#8affffff"]])
            capsule(1, [[0, darkFace ? "#d13d414b" : "#f2ffffff"],
                        [0.55, darkFace ? "#bc383c46" : "#aaffffff"],
                        [1, darkFace ? "#bf3b3e48" : "#d6ffffff"]])
        }
    }
}
