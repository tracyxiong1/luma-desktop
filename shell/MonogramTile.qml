import QtQuick
import QtQuick.Shapes

Item {
    id: tile
    required property color base
    required property int variant
    readonly property color accent: Qt.hsla((1 + base.hslHue + (variant % 8 - 3.5) * 0.042) % 1,
                                           0.83, base.hslLightness > 0.6 ? 0.78 : 0.49, 1)
    // Use the same continuous corners and 64-unit grid as the built-in tiles.
    readonly property string outline: "M25 2H39C56 2 62 8 62 25V39C62 56 56 62 39 62H25C8 62 2 56 2 39V25C2 8 8 2 25 2Z"
    Accessible.ignored: true
    Shape {
        width: 64
        height: 64
        transform: Scale {
            xScale: tile.width / 64
            yScale: tile.height / 64
        }
        component Face: ShapePath {
            strokeWidth: -1
            PathSvg { path: tile.outline }
        }
        ShapePath {
            strokeWidth: -1
            fillColor: "#65061123"
            PathSvg { path: "M25 4H39C56 4 62 10 62 27V41C62 58 56 64 39 64H25C8 64 2 58 2 41V27C2 10 8 4 25 4Z" }
        }
        Face {
            fillGradient: LinearGradient {
                x1: 0; y1: 2; x2: 0; y2: 62
                GradientStop { position: 0; color: Qt.lighter(tile.base, 1.24) }
                GradientStop { position: 1; color: Qt.darker(tile.base, 1.22) }
            }
        }
        Face {
            fillGradient: RadialGradient {
                centerX: tile.variant >= 8 ? 57 : 7
                centerY: 1
                focalX: centerX
                focalY: centerY
                centerRadius: 52
                GradientStop { position: 0; color: tile.accent }
                GradientStop { position: 1; color: Qt.alpha(tile.accent, 0) }
            }
        }
        // Close the fold against the bottom corners, leaving the initials clear.
        ShapePath {
            strokeWidth: -1
            fillGradient: LinearGradient {
                x1: 0; y1: 34; x2: 0; y2: 68
                GradientStop { position: 0; color: "#00112761" }
                GradientStop { position: 1; color: tile.accent }
            }
            PathSvg {
                path: tile.variant >= 8
                    ? "M2 30C21 59 39 46 56 56C52 60 47 62 39 62H25C8 62 2 56 2 39Z"
                    : "M62 30C43 59 25 46 8 56C12 60 17 62 25 62H39C56 62 62 56 62 39Z"
            }
        }
        ShapePath {
            strokeWidth: 0.9
            strokeColor: "#42ffffff"
            fillColor: "transparent"
            PathSvg { path: tile.variant >= 8 ? "M2 30C21 59 39 46 56 56" : "M62 30C43 59 25 46 8 56" }
        }
        ShapePath {
            strokeWidth: -1
            fillRule: ShapePath.OddEvenFill
            fillGradient: LinearGradient {
                x1: 0; y1: 2; x2: 0; y2: 62
                GradientStop { position: 0; color: "#f0ffffff" }
                GradientStop { position: 0.12; color: "#72ffffff" }
                GradientStop { position: 0.42; color: "#26ffffff" }
                GradientStop { position: 0.75; color: "#32daf0ff" }
                GradientStop { position: 1; color: "#cce3f6ff" }
            }
            PathSvg { path: tile.outline + "M25 3.3H39C55 3.3 60.7 9 60.7 25V39C60.7 55 55 60.7 39 60.7H25C9 60.7 3.3 55 3.3 39V25C3.3 9 9 3.3 25 3.3Z" }
        }
    }
}
