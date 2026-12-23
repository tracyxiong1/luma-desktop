import QtQuick
import QtQuick.Shapes

Item {
    id: battery
    required property var level
    required property color ink
    required property bool contrast
    property bool shadow: false
    readonly property bool charging: level.state === 1
    readonly property bool warning: !charging && !!level.warning
    readonly property color rim: contrast ? ink : Qt.alpha(ink, ink.a * 0.75)
    width: 26
    height: 14
    Accessible.ignored: true

    Shape {
        anchors.fill: parent
        ShapePath {
            strokeColor: battery.rim
            strokeWidth: 1
            fillColor: "transparent"
            // Break the rim where the bolt crosses it, including over light wallpaper.
            PathSvg {
                path: "M10 1.5H4A3 3 0 0 0 1 4.5V9.5A3 3 0 0 0 4 12.5H8.5"
                    + (battery.charging ? "M13 12.5" : "H13")
                    + "H19A3 3 0 0 0 22 9.5V4.5A3 3 0 0 0 19 1.5H14.5"
                    + (battery.charging ? "" : "Z")
            }
        }
        ShapePath {
            strokeWidth: -1
            fillColor: battery.rim
            PathSvg { path: "M23.5 5A2 2 0 0 1 23.5 9Z" }
        }
        ShapePath {
            strokeWidth: -1
            fillColor: battery.ink
            PathSvg {
                path: battery.charging ? "M13 0L7.5 8H11L10 14L16 6H12Z"
                    : battery.warning ? "M10.5 3H12.5V8H10.5ZM10.5 9H12.5V11H10.5Z" : ""
            }
        }
    }
    // Reveal the two sides of the gauge around the status mark. Clipping
    // the fill alone keeps the mark readable at any charge level.
    Item {
        // Center the fill on the rim at x=11.5. Software clipping rounds
        // the origin to a logical pixel before applying the output scale.
        x: 3
        y: 3
        height: 8
        // On the software renderer an empty rounded clip can reveal
        // the whole colored fill. Keep a visible sliver until zero.
        readonly property real percent: Math.min(100, battery.level.percentage ?? 0)
        width: percent > 0 ? Math.max(1, 17 * percent / 100) : 0
        clip: battery.warning || battery.charging
        visible: width > 0
        Rectangle {
            anchors.fill: parent
            visible: !parent.clip
            radius: Math.min(1.5, width / 2)
            color: battery.ink
        }
        Shape {
            visible: parent.clip
            width: 17
            height: 8
            ShapePath {
                strokeWidth: -1
                fillColor: battery.shadow || battery.contrast ? battery.ink
                    : battery.charging ? "#30d158" : battery.warning ? "#ff453a" : battery.ink
                PathSvg {
                    path: "M1.5 0A1.5 1.5 0 0 0 0 1.5V6.5A1.5 1.5 0 0 0 1.5 8"
                        + (battery.charging ? "H6.4L6.7 6H2.6L6.7 0Z M10.4 0L10.1 2H15L10.5 8"
                           : "H6.5V0Z M10.5 0V8")
                        + "H15.5A1.5 1.5 0 0 0 17 6.5V1.5A1.5 1.5 0 0 0 15.5 0Z"
                }
            }
        }
    }
}
