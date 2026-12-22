import QtQuick
import QtQuick.Shapes

Shape {
    id: icon
    required property string location
    required property color ink
    width: 17
    height: 17
    Accessible.ignored: true

    function circle(x, y, r) {
        return "M" + (x-r) + " " + y + "a" + r + " " + r + " 0 1 0 " + (2*r)
            + " 0a" + r + " " + r + " 0 1 0 " + (-2*r) + " 0Z"
    }

    readonly property string outline: {
        switch (location) {
        case "Star":
        case "StarFilled":
            return "M8.5 1.6L10.65 6.05L15.54 6.71L11.97 10.13L12.85 14.99L8.5 12.65L4.15 14.99L5.03 10.13L1.46 6.71L6.35 6.05Z"
        case "Remove": return circle(8.5, 8.5, 6.25) + "M5.5 8.5H11.5"
        case "Disclosure": return "M6.5 4.5L10.5 8.5L6.5 12.5"
        case "Folder": return "M1.5 5.5H15.5V13Q15.5 14.5 14 14.5H3Q1.5 14.5 1.5 13V4Q1.5 2.5 3 2.5H6.5L9.5 5.5"
        case "Grip": {
            let dots = ""
            for (const x of [6.5, 10.5])
                for (const y of [4.5, 8.5, 12.5])
                    dots += circle(x, y, 1.1)
            return dots
        }
        case "Home": return "M1 8L8.5 1.5L16 8M3 7V15H7V10H10V15H14V7"
        case "Desktop": return "M2.5 2.5H14.5Q16 2.5 16 4V11Q16 12.5 14.5 12.5H2.5Q1 12.5 1 11V4Q1 2.5 2.5 2.5ZM8.5 13V15M5 15H12"
        case "Documents": return "M3.5 1.5H10L14 5.5V15.5H3.5ZM10 2V5.5H13.5"
        case "Pictures": return "M3 2.5H14Q16 2.5 16 4.5V12.5Q16 14.5 14 14.5H3Q1 14.5 1 12.5V4.5Q1 2.5 3 2.5Z"
            + circle(5.5, 6.4, 1.1) + "M1.5 12.5L5 9.5L8 12L12 7.5L15.8 11.5"
        case "Music": return "M6.5 12.5V4L14.5 2V10.5M6.5 7L14.5 5"
            + "M6.5 12.5C6.5 15.7 1.5 16 1.5 13.7Q1.5 11.8 6.5 11.3Z"
            + "M14.5 10.5C14.5 13.7 9.5 14 9.5 11.7Q9.5 9.8 14.5 9.3Z"
        case "Movies": return "M3 2H14Q15.5 2 15.5 3.5V13.5Q15.5 15 14 15H3Q1.5 15 1.5 13.5V3.5Q1.5 2 3 2Z"
            + "M4.5 2V15M12.5 2V15M1.5 6H4.5M1.5 11H4.5M12.5 6H15.5M12.5 11H15.5M4.5 8.5H12.5"
        case "Downloads": return circle(8.5, 8.5, 7) + "M8.5 4V12M5.5 9L8.5 12L11.5 9"
        default: return "M3.5 3H13.5Q15.5 3 15.5 5V12Q15.5 14 13.5 14H3.5Q1.5 14 1.5 12V5Q1.5 3 3.5 3ZM2 9H15M11 11.5H13"
        }
    }
    ShapePath {
        strokeColor: icon.location === "Grip" ? "transparent" : icon.ink
        strokeWidth: 1.4
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        fillColor: icon.location === "Grip" || icon.location === "StarFilled" ? icon.ink : "transparent"
        PathSvg { path: icon.outline }
    }
}
