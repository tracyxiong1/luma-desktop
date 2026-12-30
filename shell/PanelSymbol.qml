import QtQuick
import QtQuick.Shapes

SymbolShape {
    id: icon
    required property string glyph
    required property color ink
    property bool quiet: false
    property bool filledBell: false

    readonly property string outline: {
        switch (glyph) {
        case "compose": return "M9 3.5H4.5Q2 3.5 2 6V13.5Q2 16 4.5 16H12Q14.5 16 14.5 13.5V9M6 12L7 9L14.5 1.5L16.5 3.5L9 11Z"
        case "save":
        case "save_as": return "M9 2V11M5.5 7.5L9 11L12.5 7.5M3 10V13.5Q3 15.5 5 15.5H13Q15 15.5 15 13.5V10"
            + (glyph === "save_as" ? "M14.5 1V5M12.5 3H16.5" : "")
        case "print": return "M4.5 5.5V1.8H13.5V5.5M4.5 13H2V7Q2 5.5 3.5 5.5H14.5Q16 5.5 16 7V13H13.5"
            + "M4.5 10H13.5V16H4.5ZM12.5 7.8H13.5"
        case "undo": return "M7 2L2 7L7 12M2 7H12C17 7 17 15 12 15H9"
        case "redo": return "M11 2L16 7L11 12M16 7H6C1 7 1 15 6 15H9"
        case "select_all": return "M2 6V2H6M12 2H16V6M16 12V16H12M6 16H2V12M6 6H12V12H6Z"
        case "menu_check": return "M3.5 9L7.5 13L14.5 5"
        case "icon_view": return box(2, 2, 5.5, 5.5, 1.3) + box(10.5, 2, 5.5, 5.5, 1.3)
            + box(2, 10.5, 5.5, 5.5, 1.3) + box(10.5, 10.5, 5.5, 5.5, 1.3)
        case "list_view": return "M2 4.5H3M6 4.5H16M2 9.5H3M6 9.5H16M2 14.5H3M6 14.5H16"
        case "column_view": return box(1.5, 3, 15, 12, 1.7) + "M6.5 3V15M11.5 3V15"
        case "gallery_view": return box(2, 2.5, 14, 9, 1.6) + "M2 15H5M7.5 15H10.5M13 15H16"
        case "show_hidden": return "M1 9C5 2 13 2 17 9C13 16 5 16 1 9Z" + circle(2.5)
        case "sidebar": return box(1.5, 3, 15, 12, 2.5) + "M7 3V15M4 6.5H4.5M4 9H4.5"
        case "path_bar": return box(1.5, 3, 15, 12, 2.5) + "M4 7L6 9L4 11M9 9H13"
        case "status_bar": return box(1.5, 3, 15, 12, 2.5) + "M2 10.5H16M7 13H11"
        case "refresh": return "M13.81 4.78A6.4 6.4 0 1 1 8.28 2.64M6.5 0.9L9 2.7L7 5"
        case "new_tab": return box(2, 2, 14, 14, 3) + "M5 9H13M9 5V13"
        case "folder":
        case "new_folder": return "M1.5 4H7L9 6H16.5V15H1.5Z" + (glyph === "new_folder" ? "M6.5 10.5H11.5M9 8V13" : "")
        case "open_with": return "M7 4H3V15H14V11M8 10L15 3M10 3H15V8"
        case "info": return circle(7) + "M9 5V5.5M8 8H9V13M8 13H10"
        case "reopen": return "M2 3V8H7M2 8C5 0 16 1 16 9C16 16 8 18 4 13"
        case "cut": return circle(2.5, 4.5, 5) + circle(2.5, 4.5, 13) + "M6.5 6.5L16 15M6.5 11.5L16 3"
        case "copy":
        case "duplicate": return box(2, 6, 10, 10, 2) + "M6 4V2H16V12H14"
            + (glyph === "duplicate" ? "M4.5 11H9.5M7 8.5V13.5" : "")
        case "rename": return "M2 16L3 12L13 2L16 5L6 15ZM11 4L14 7"
        case "move_here": return "M2 10V15H16V10M9 2V11M5 7L9 11L13 7"
        case "back": return "M11 5L7 9L11 13"
        case "up": return "M3 9L9 3L15 9M9 3V16"
        case "trash": return "M2 5H16M7 2H11M4 5L5 16H13L14 5M7 8L7.5 13M11 8L10.5 13"
        case "clipboard": return "M6 3.5H3V16H15V3.5H12M6 9H12M6 12H10" + box(6, 1.5, 6, 4, 1.5)
        case "disclosure":
        case "disclose": return "M7 5L11 9L7 13"
        case "zoom_in":
        case "zoom_out":
        case "actual_size":
        case "search": return circle(5.1, 7.5, 7.5) + "M11.4 11.4L15.5 15.5"
            + (glyph === "zoom_in" ? "M5.3 7.5H9.7M7.5 5.3V9.7" : glyph === "zoom_out"
                ? "M5.3 7.5H9.7" : glyph === "actual_size" ? "M6.5 6.3L7.8 5.4V9.6" : "")
        case "desktops": return "M2.5 3.5H7.5V7.5H2.5ZM10.5 3.5H15.5V7.5H10.5ZM2.5 10.5H7.5V14.5H2.5ZM10.5 10.5H15.5V14.5H10.5Z"
        case "application_overview":
        case "windows": return "M2.5 6.5H12.5V14.5H2.5ZM5.5 4H15.5V11.5"
        case "new_window":
        case "activate": return box(2, 3, 14, 12, 2) + "M2 6.5H16" + (glyph === "new_window" ? "M9 9V13M7 11H11" : "")
        case "move_window_here":
        case "move_application_here":
        case "move_window_to_workspace": return box(1.5, 3, 15, 12, 2) + "M5 9H13M10 6L13 9L10 12"
        case "minimize_application":
        case "restore_application": return box(1.5, 5.5, 11, 10, 1.5) + "M5 3H16V12M4.5 10.5H9.5"
            + (glyph === "restore_application" ? "M7 8V13" : "")
        case "minimize": return circle(7) + "M5.5 9H12.5"
        case "maximize": return box(1.5, 2.5, 15, 13, 2)
        case "unmaximize":
        case "untile": return box(2, 6, 10, 10, 1.5) + "M6 4V2H16V12H14"
        case "fullscreen": return "M3 8V3H8M3 3L8 8M15 10V15H10M15 15L10 10"
        case "unfullscreen": return "M3 8H8V3M3 3L8 8M15 10H10V15M15 15L10 10"
        case "center": return box(1.5, 2.5, 15, 13, 2) + box(5.5, 6.5, 7, 5, 1)
        case "move_to_other_display": return box(1.5, 2.5, 15, 11, 1.5) + "M6 16H12M5.5 8H12.5M10 5.5L12.5 8L10 10.5"
        case "dismiss": return "M5 5L13 13M13 5L5 13"
        case "close": return circle(7) + "M6.5 6.5L11.5 11.5M11.5 6.5L6.5 11.5"
        case "controls": return box(1.7, 10.5, 14.6, 5.5, 2.75)
        case "notifications": return quiet ? "" : bell + "M9 2.5V1.5M7.5 15.5Q9 17 10.5 15.5"
        default: return ""
        }
    }
    readonly property string bell: "M3 13Q4.5 11 4.5 8C4.5 1 13.5 1 13.5 8Q13.5 11 15 13Z"
    readonly property string solid: {
        switch (glyph) {
        case "luma": return "M9 1C10.35 6.1 11.9 7.65 17 9C11.9 10.35 10.35 11.9 9 17C7.65 11.9 6.1 10.35 1 9C6.1 7.65 7.65 6.1 9 1Z"
        case "menu_radio": return circle(3.5)
        case "more": return circle(1.35, 4, 9) + circle(1.35) + circle(1.35, 14, 9)
        case "maximize": return "M4 5H14V13H4Z"
        case "controls": return box(1, 1.5, 16, 6.5, 3.25) + circle(2.1, 4.5, 4.75) + circle(1.65, 13.3, 13.25)
        case "notifications": return quiet ? "M8 1.5C-1 3 0 16.5 9 16.5C12.5 16.5 15.5 14 16.5 10.5C10.5 13 5.5 7.5 8 1.5Z"
            : filledBell ? bell : ""
        default: return ""
        }
    }
    ShapePath {
        strokeWidth: -1
        fillColor: icon.ink
        fillRule: ShapePath.OddEvenFill
        PathSvg { path: icon.solid }
    }
    ShapePath {
        strokeWidth: icon.glyph === "menu_check" ? 1.9 : icon.glyph === "notifications" ? 1.7
            : ["zoom_in", "zoom_out", "actual_size", "search"].includes(icon.glyph) ? 1.65 : 1.4
        strokeColor: icon.ink
        fillColor: "transparent"
        joinStyle: ShapePath.RoundJoin
        capStyle: ShapePath.RoundCap
        PathSvg { path: icon.outline }
    }
}
