import QtQuick
import QtQuick.Shapes

Shape {
    id: icon
    required property string glyph
    required property color ink
    property bool currentDesktop: false
    width: 16
    height: 16
    Accessible.ignored: true

    readonly property string outline: {
        switch (glyph) {
        case "create": return "M2.5 8H13.5M8 2.5V13.5"
        case "edit_desktop_name": return "M2 14L3 10L11 2L14 5L6 13ZM9 4L12 7"
        case "show_desktop":
        case "hide_desktop":
            return "M3 2H13Q15 2 15 4V10Q15 12 13 12H3Q1 12 1 10V4Q1 2 3 2ZM6 14H10"
                + (glyph === "hide_desktop" ? "M4 5H11V9H4Z" : "")
        case "show_window_overview":
            return "M2 2H6Q7 2 7 3V13Q7 14 6 14H2Q1 14 1 13V3Q1 2 2 2Z"
                + "M10 2H14Q15 2 15 3V6Q15 7 14 7H10Q9 7 9 6V3Q9 2 10 2Z"
                + "M10 9H14Q15 9 15 10V13Q15 14 14 14H10Q9 14 9 13V10Q9 9 10 9Z"
        case "show_application_overview":
            return "M2 6H10Q11 6 11 7V13Q11 14 10 14H2Q1 14 1 13V7Q1 6 2 6ZM5 3H15V10"
        case "move": return "M2 8H14M9 3L14 8L9 13"
        case "close":
        case "cancel_desktop_name": return "M4 4L12 12M4 12L12 4"
        case "switch": return currentDesktop ? "M2 8L6 12L14 4" : ""
        case "rename": return "M2 8L6 12L14 4"
        default: return ""
        }
    }
    ShapePath {
        strokeColor: icon.ink
        strokeWidth: 1.35
        joinStyle: ShapePath.RoundJoin
        capStyle: ShapePath.RoundCap
        fillColor: "transparent"
        PathSvg { path: icon.outline }
    }
}
