import QtQuick
import QtQuick.Shapes

Rectangle {
    id: groupFace
    required property var appearance
    required property real emphasis
    opacity: appearance.highContrast ? 1 : 0.55 + 0.45 * emphasis
    height: 32
    radius: height / 2
    readonly property bool dark: appearance.scheme === "dark"
    border.color: appearance.highContrast ? appearance.tokens.colors.border : "transparent"
    color: appearance.highContrast ? appearance.tokens.colors.surface : dark ? "#36000000" : "#1818181c"
    // The lower pixel of the base remains visible as a contact shadow.
    // Keep the edge light directional so dark groups don't get a white outline.
    // Draw both layers in the first scene graph sync. The arc radius is
    // constrained by the width of a single button during layout changes.
    Shape {
        id: surface
        anchors.fill: parent
        visible: !groupFace.appearance.highContrast

        function capsule(inset) {
            const r = Math.min(height - 1, width) / 2 - inset
            if (r <= 0) return ""
            const top = (height - 1) / 2 - r
            const left = inset + r
            const right = width - left
            const arc = "a" + r + " " + r + " 0 0 1 0 "
            return "M" + left + " " + top + "H" + right + arc + (2*r)
                + "H" + left + arc + (-2*r) + "Z"
        }

        ShapePath {
            strokeColor: "transparent"
            fillGradient: LinearGradient {
                x1: 0; x2: 0; y1: 0; y2: surface.height - 1
                GradientStop { position: 0; color: groupFace.dark ? "#45ffffff" : "#ffffff" }
                GradientStop { position: 0.16; color: groupFace.dark ? "#18ffffff" : "#b8ffffff" }
                GradientStop { position: 0.78; color: groupFace.dark ? "#0fffffff" : "#58ffffff" }
                GradientStop { position: 1; color: groupFace.dark ? "#22ffffff" : "#8affffff" }
            }
            PathSvg { path: surface.capsule(0) }
        }
    }
    Shape {
        anchors.fill: parent
        visible: surface.visible
        ShapePath {
            strokeColor: "transparent"
            fillGradient: LinearGradient {
                x1: 0; x2: 0; y1: 1; y2: surface.height - 2
                GradientStop { position: 0; color: groupFace.dark ? "#d1414145" : "#f2ffffff" }
                GradientStop { position: 0.55; color: groupFace.dark ? "#bc3b3b3f" : "#aaffffff" }
                GradientStop { position: 1; color: groupFace.dark ? "#bf3e3e42" : "#d6ffffff" }
            }
            PathSvg { path: surface.capsule(1) }
        }
    }
}
