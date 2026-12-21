import QtQuick
import QtQuick.Shapes

Shape {
    width: 18
    height: 18
    Accessible.ignored: true

    function circle(r, x = 9, y = 9) {
        return "M" + (x-r) + " " + y + "a" + r + " " + r + " 0 1 0 " + (2*r)
             + " 0a" + r + " " + r + " 0 1 0 " + (-2*r) + " 0Z"
    }
    function box(x, y, w, h, r) {
        const arc = "a" + r + " " + r + " 0 0 1 "
        return "M" + (x+r) + " " + y + "h" + (w-2*r) + arc + r + " " + r
            + "v" + (h-2*r) + arc + (-r) + " " + r
            + "h" + (2*r-w) + arc + (-r) + " " + (-r)
            + "v" + (2*r-h) + arc + r + " " + (-r) + "Z"
    }
}
