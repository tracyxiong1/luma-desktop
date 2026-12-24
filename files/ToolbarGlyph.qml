import QtQuick
import QtQuick.Shapes

// Native paths are ready during the first scene graph sync, including when
// controls move between the title bar and the compact navigation row.
Shape {
    id: icon
    required property string symbol
    required property color ink
    required property color cutout
    width: 20
    height: 20
    Accessible.ignored: true

    function circle(x, y, r) {
        return "M" + (x-r) + " " + y + "a" + r + " " + r + " 0 1 0 " + (2*r)
            + " 0a" + r + " " + r + " 0 1 0 " + (-2*r) + " 0Z"
    }

    readonly property string outline: {
        const picker = "M13 8.5L16 11.5L19 8.5"
        const folder = "M2 16V4H8L10 6H18V16Z"
        const sidebar = "M4.25 3.5H15.75Q18.25 3.5 18.25 6V14Q18.25 16.5 15.75 16.5H4.25Q1.75 16.5 1.75 14V6Q1.75 3.5 4.25 3.5ZM8 4V16"
        const eye = "M1 10C6 2 14 2 19 10C14 18 6 18 1 10Z"
        switch (symbol) {
        case "tabs": return "M4 6H12Q14 6 14 8V15Q14 17 12 17H4Q2 17 2 15V8Q2 6 4 6ZM6 3H16Q18 3 18 5V13M5 10L8 13L11 10"
        case "restoreTab": return "M11 4.5A6.5 6.5 0 1 1 4.82 13M11 4.5H4M7 1.5L4 4.5L7 7.5"
        case "sidebar": return sidebar + "M4.5 7H5M4.5 10H5M4.5 13H5"
        case "sidebarClosed": return sidebar
        case "back": return "M13 4L7 10L13 16"
        case "forward": return "M7 4L13 10L7 16"
        case "location": return folder + "M5 11H14M11 8L14 11L11 14"
        case "parent": return "M4 10L10 4L16 10M10 4V17"
        case "refresh": return "M16.21 8.08A6.5 6.5 0 1 1 14.6 5.4M14.6 1.8V5.4H11"
        case "sortPicker": return "M1 5.5H10M1 10H7M1 14.5H4" + picker
        case "sizeSmall": return "M4 7H7Q8.5 7 8.5 8.5V11.5Q8.5 13 7 13H4Q2.5 13 2.5 11.5V8.5Q2.5 7 4 7Z" + picker
        case "sizeMedium": return "M3.5 6H7.5Q9.5 6 9.5 8V12Q9.5 14 7.5 14H3.5Q1.5 14 1.5 12V8Q1.5 6 3.5 6Z" + picker
        case "sizeLarge": return "M3 5H9Q11 5 11 7V13Q11 15 9 15H3Q1 15 1 13V7Q1 5 3 5Z" + picker
        case "ascending": return "M2 5H5M2 10H8M2 15H11M15 4V16M12 7L15 4L18 7"
        case "descending": return "M2 5H11M2 10H8M2 15H5M15 4V16M12 13L15 16L18 13"
        case "visible": return eye + circle(10, 10, 2.6)
        case "hidden": return eye + circle(10, 10, 2.6) + "M3 3L17 17"
        case "addTab": return "M4 10H16M10 4V16"
        case "inlineCloseTab": return "M6.5 6.5L13.5 13.5M6.5 13.5L13.5 6.5"
        case "closeTab": return "M5 5L15 15M5 15L15 5"
        case "window": return "M2 3H18V17H2ZM2 7H18M10 9.5V14.5M7.5 12H12.5"
        case "folder": return folder + "M10 8.5V13.5M7.5 11H12.5"
        case "more": return circle(10, 10, 8)
        case "undo": return "M7 3L3 7L7 11M3 7H12C19 7 19 16 12 16H8"
        case "queue": return "M7 5H17M7 10H17M7 15H17"
        case "history": return circle(10, 10, 8) + "M10 5V10L14 12"
        case "search": return circle(8.5, 8.5, 6) + "M13 13L18 18"
        case "clearText": return "M7.5 7.5L12.5 12.5M7.5 12.5L12.5 7.5"
        case "clear": return circle(10, 10, 8) + "M7 7L13 13M7 13L13 7"
        case "grid": return "M3 3H8V8H3ZM12 3H17V8H12ZM3 12H8V17H3ZM12 12H17V17H12Z"
        case "list": return "M3 5H17M3 10H17M3 15H17"
        default: return ""
        }
    }
    ShapePath {
        fillColor: icon.ink
        strokeColor: "transparent"
        PathSvg {
            path: {
                switch (icon.symbol) {
                case "more": return icon.circle(6,10,1) + icon.circle(10,10,1) + icon.circle(14,10,1)
                case "queue": return icon.circle(3,5,1) + icon.circle(3,10,1) + icon.circle(3,15,1)
                case "clearText": return icon.circle(10,10,7)
                default: return ""
                }
            }
        }
    }
    ShapePath {
        strokeColor: icon.symbol === "clearText" ? icon.cutout : icon.ink
        strokeWidth: 1.5
        fillColor: "transparent"
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        PathSvg { path: icon.outline }
    }
}
