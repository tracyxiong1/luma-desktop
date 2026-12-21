import QtQuick
import QtQuick.Shapes

Shape {
    id: icon
    required property string action
    required property color ink
    property bool verticalDock: false
    property string desktopItemOrder: ""
    width: 18
    height: 18
    Accessible.ignored: true
    rotation: action.startsWith("shift")
        ? (verticalDock ? 90 : 0) + (action.endsWith("Back") ? 180 : 0) : 0

    function circle(r) {
        return "M" + (9-r) + " 9a" + r + " " + r + " 0 1 0 " + (2*r)
             + " 0a" + r + " " + r + " 0 1 0 " + (-2*r) + " 0Z"
    }
    function box(x, y, w, h, r) {
        const arc = "a" + r + " " + r + " 0 0 1 "
        return "M" + (x+r) + " " + y + "h" + (w-2*r) + arc + r + " " + r
            + "v" + (h-2*r) + arc + (-r) + " " + r
            + "h" + (2*r-w) + arc + (-r) + " " + (-r)
            + "v" + (2*r-h) + arc + r + " " + (-r) + "Z"
    }
    readonly property string outline: {
        switch (action) {
        case "Home": return "M1 8.5L9 1.5L17 8.5M3 7V16H7V11H11V16H15V7"
        case "folder": return "M1.5 4Q1.5 2.5 3 2.5H7L9 5H15Q16.5 5 16.5 6.5V14Q16.5 15.5 15 15.5H3Q1.5 15.5 1.5 14ZM2 7.5H16"
        case "steps": return box(1.5, 2.5, 3, 3, 1) + box(1.5, 7.5, 3, 3, 1)
            + box(1.5, 12.5, 3, 3, 1) + "M8 4H16M8 9H16M8 14H16"
        case "OpenDesktop": return box(1, 2.5, 16, 11, 1.75) + "M9 13.5V16M5.5 16H12.5"
        case "OpenDocuments": return "M4 1.5H10L14.5 6V16.5H4ZM10 1.5V6H14.5M6.5 9.5H12M6.5 12.5H10.5"
        case "OpenDownloads": return circle(7.5) + "M9 5V13M5.5 9.5L9 13L12.5 9.5"
        case "OpenFilesystem": return box(1.5, 3, 15, 12, 2) + "M2 10H16M12 12.5H14"
        case "openApp": return "M8 3H4Q2 3 2 5V14Q2 16 4 16H13Q15 16 15 14V10M8 10L16 2M10.5 2H16V7.5"
        case "pin":
        case "unpin": return circle(7) + "M5.5 9H12.5" + (action === "pin" ? "M9 5.5V12.5" : "")
        case "NewWindow": return box(1.5, 2.5, 15, 13, 2) + "M2 6H16M9 8.5V13M6.75 10.75H11.25"
        case "OpenTrash":
        case "ReviewEmptyTrash": return "M2 4.5H16M7 2H11M4 5L5 16H13L14 5"
            + (action === "OpenTrash" ? "M7.5 7.5V13M10.5 7.5V13" : "M7 8L11 12M11 8L7 12")
        case "": return circle(5.5) + circle(2) + "M2 9H3.5M14.5 9H16M9 2V3.5M9 14.5V16"
            + "M4.05 4.05L5.11 5.11M12.89 12.89L13.95 13.95M4.05 13.95L5.11 12.89M12.89 5.11L13.95 4.05"
        case "system:session.lock": return box(4, 8, 10, 8, 2) + "M6 8V5A3 3 0 0 1 12 5V8"
        case "submenu:order": return "M3 4H16M3 9H12.25M3 14H8.5"
        case "system:desktop.show": return box(1.5, 3, 15, 10, 2) + "M9 13V15.5M6 15.5H12"
        }
        if (action.startsWith("shift"))
            return "M3 9H14M9 4L14 9L9 14" + (action.startsWith("shiftEdge") ? "M16 3V15" : "")
        if (action.startsWith("system:dnd."))
            return "M8 2C-1 3.5 1 16 9 16Q14 16 16 10.5C10 13 5 7 8 2Z"
                + (action.endsWith(".off") ? "M2 2L16 16" : "")
        if (action.startsWith("system:desktop_order."))
            return action === "system:desktop_order." + desktopItemOrder ? "M3 9L7 13L15 4" : ""
        if (action.startsWith("system:desktop_items."))
            return box(2, 2, 6, 6, 1.3) + box(10, 2, 6, 6, 1.3)
                + box(2, 10, 6, 6, 1.3) + box(10, 10, 6, 6, 1.3)
        if (action.startsWith("system:desktop_calendar."))
            return box(2, 3, 14, 13, 2) + "M2 7H16M6 1.5V4.5M12 1.5V4.5" + box(5, 10, 2, 2, 0.5)
        return box(2, 6, 11, 9, 1.5) + "M5 4V3H16V12H15"
    }
    ShapePath {
        strokeWidth: 1.4
        strokeColor: icon.ink
        fillColor: "transparent"
        joinStyle: ShapePath.RoundJoin
        capStyle: ShapePath.RoundCap
        PathSvg { path: icon.outline }
    }
}
