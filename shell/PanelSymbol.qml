import QtQuick

Canvas {
    required property string glyph
    required property color ink
    property int signalPercent: 100
    onSignalPercentChanged: requestPaint()
    property bool quiet: false
    property bool filledBell: false
    onFilledBellChanged: requestPaint()
    onGlyphChanged: requestPaint()
    // A fixed backing size survives output changes without a new Qt screen.
    property int density: 2
    width: 18 * density
    height: width
    scale: 1 / density
    Accessible.ignored: true
    onQuietChanged: requestPaint()
    onInkChanged: requestPaint()
    onVisibleChanged: if (visible) requestPaint()
    onPaint: {
        const pen = getContext("2d")
        pen.reset()
        pen.scale(density, density)
        pen.strokeStyle = ink
        pen.lineWidth = 1.4
        pen.lineCap = "round"
        pen.lineJoin = "round"
        pen.beginPath()
        switch (glyph) {
        case "luma":
            // Four identical curved rays, independent of the text fallback font.
            pen.translate(9, 9)
            pen.moveTo(0, -8)
            for (let i = 0; i < 4; ++i) {
                pen.bezierCurveTo(1.35, -2.9, 2.9, -1.35, 8, 0)
                pen.rotate(Math.PI / 2)
            }
            pen.closePath()
            pen.fillStyle = ink
            pen.fill()
            return
        case "wifi":
            pen.lineWidth = 2
            for (const radius of [11, 7.5, 4]) {
                pen.beginPath()
                pen.globalAlpha = signalPercent < 0 || radius === 11 && signalPercent < 67
                    || radius === 7.5 && signalPercent < 34 ? 0.28 : 1
                pen.moveTo(9 - radius * Math.SQRT1_2, 14 - radius * Math.SQRT1_2)
                pen.arc(9, 14, radius, 1.25 * Math.PI, 1.75 * Math.PI)
                pen.stroke()
            }
            pen.beginPath()
            // A connection without a reading keeps its dot but lights no arcs.
            pen.globalAlpha = 1
            pen.moveTo(8.9, 14); pen.lineTo(9.1, 14)
            break
        case "ethernet":
            pen.lineWidth = 1.8
            pen.moveTo(5, 4.5); pen.lineTo(1, 9); pen.lineTo(5, 13.5)
            pen.moveTo(13, 4.5); pen.lineTo(17, 9); pen.lineTo(13, 13.5)
            for (const x of [6, 9, 12]) {
                pen.moveTo(x, 9); pen.lineTo(x + 0.1, 9)
            }
            break
        case "compose":
            pen.moveTo(9, 3.5); pen.lineTo(4.5, 3.5); pen.quadraticCurveTo(2, 3.5, 2, 6)
            pen.lineTo(2, 13.5); pen.quadraticCurveTo(2, 16, 4.5, 16)
            pen.lineTo(12, 16); pen.quadraticCurveTo(14.5, 16, 14.5, 13.5); pen.lineTo(14.5, 9)
            pen.moveTo(6, 12); pen.lineTo(7, 9); pen.lineTo(14.5, 1.5); pen.lineTo(16.5, 3.5)
            pen.lineTo(9, 11); pen.closePath()
            break
        case "save":
        case "save_as":
            pen.moveTo(9, 2); pen.lineTo(9, 11)
            pen.moveTo(5.5, 7.5); pen.lineTo(9, 11); pen.lineTo(12.5, 7.5)
            pen.moveTo(3, 10); pen.lineTo(3, 13.5); pen.quadraticCurveTo(3, 15.5, 5, 15.5)
            pen.lineTo(13, 15.5); pen.quadraticCurveTo(15, 15.5, 15, 13.5); pen.lineTo(15, 10)
            if (glyph === "save_as") {
                pen.moveTo(14.5, 1); pen.lineTo(14.5, 5); pen.moveTo(12.5, 3); pen.lineTo(16.5, 3)
            }
            break
        case "undo":
        case "redo":
            if (glyph === "redo") {
                pen.translate(18, 0)
                pen.scale(-1, 1)
            }
            pen.moveTo(7, 2); pen.lineTo(2, 7); pen.lineTo(7, 12)
            pen.moveTo(2, 7); pen.lineTo(12, 7)
            pen.bezierCurveTo(17, 7, 17, 15, 12, 15)
            pen.lineTo(9, 15)
            break
        case "select_all":
            for (let i = 0; i < 4; ++i) {
                pen.moveTo(2, 6); pen.lineTo(2, 2); pen.lineTo(6, 2)
                pen.translate(18, 0)
                pen.rotate(Math.PI / 2)
            }
            pen.rect(6, 6, 6, 6)
            break
        case "menu_check":
            pen.lineWidth = 1.9
            pen.moveTo(3.5, 9); pen.lineTo(7.5, 13); pen.lineTo(14.5, 5)
            break
        case "menu_radio":
            pen.fillStyle = ink
            pen.arc(9, 9, 3.5, 0, 2 * Math.PI)
            pen.fill()
            return
        case "icon_view":
            for (let x of [2, 10.5])
                for (let y of [2, 10.5])
                    pen.roundedRect(x, y, 5.5, 5.5, 1.3, 1.3)
            break
        case "list_view":
            for (let y of [4.5, 9.5, 14.5]) {
                pen.moveTo(2, y); pen.lineTo(3, y)
                pen.moveTo(6, y); pen.lineTo(16, y)
            }
            break
        case "show_hidden":
            pen.moveTo(1, 9)
            pen.bezierCurveTo(5, 2, 13, 2, 17, 9)
            pen.bezierCurveTo(13, 16, 5, 16, 1, 9)
            pen.moveTo(11.5, 9); pen.arc(9, 9, 2.5, 0, 2 * Math.PI)
            break
        case "sidebar":
            pen.roundedRect(1.5, 3, 15, 12, 2.5, 2.5)
            pen.moveTo(7, 3); pen.lineTo(7, 15)
            pen.moveTo(4, 6.5); pen.lineTo(4.5, 6.5)
            pen.moveTo(4, 9); pen.lineTo(4.5, 9)
            break
        case "refresh":
            pen.arc(9, 9, 6.4, -0.72, 4.6)
            pen.moveTo(6.5, 0.9); pen.lineTo(9, 2.7); pen.lineTo(7, 5)
            break
        case "new_tab":
            pen.roundedRect(2, 2, 14, 14, 3, 3)
            pen.moveTo(5, 9); pen.lineTo(13, 9)
            pen.moveTo(9, 5); pen.lineTo(9, 13)
            break
        case "new_folder":
        case "folder":
            pen.moveTo(1.5, 4); pen.lineTo(7, 4); pen.lineTo(9, 6)
            pen.lineTo(16.5, 6); pen.lineTo(16.5, 15); pen.lineTo(1.5, 15)
            pen.closePath()
            if (glyph === "new_folder") {
                pen.moveTo(6.5, 10.5); pen.lineTo(11.5, 10.5)
                pen.moveTo(9, 8); pen.lineTo(9, 13)
            }
            break
        case "open_with":
            pen.moveTo(7, 4); pen.lineTo(3, 4); pen.lineTo(3, 15)
            pen.lineTo(14, 15); pen.lineTo(14, 11)
            pen.moveTo(8, 10); pen.lineTo(15, 3)
            pen.moveTo(10, 3); pen.lineTo(15, 3); pen.lineTo(15, 8)
            break
        case "info":
            pen.arc(9, 9, 7, 0, 2 * Math.PI)
            pen.moveTo(9, 5); pen.lineTo(9, 5.5)
            pen.moveTo(8, 8); pen.lineTo(9, 8); pen.lineTo(9, 13)
            pen.moveTo(8, 13); pen.lineTo(10, 13)
            break
        case "reopen":
            pen.moveTo(2, 3); pen.lineTo(2, 8); pen.lineTo(7, 8)
            pen.moveTo(2, 8); pen.bezierCurveTo(5, 0, 16, 1, 16, 9)
            pen.bezierCurveTo(16, 16, 8, 18, 4, 13)
            break
        case "cut":
            for (const y of [5, 13]) {
                pen.moveTo(7, y); pen.arc(4.5, y, 2.5, 0, Math.PI * 2)
            }
            pen.moveTo(6.5, 6.5); pen.lineTo(16, 15)
            pen.moveTo(6.5, 11.5); pen.lineTo(16, 3)
            break
        case "copy":
        case "duplicate":
            pen.roundedRect(2, 6, 10, 10, 2, 2)
            pen.moveTo(6, 4); pen.lineTo(6, 2); pen.lineTo(16, 2)
            pen.lineTo(16, 12); pen.lineTo(14, 12)
            if (glyph === "duplicate") {
                pen.moveTo(4.5, 11); pen.lineTo(9.5, 11)
                pen.moveTo(7, 8.5); pen.lineTo(7, 13.5)
            }
            break
        case "rename":
            pen.moveTo(2, 16); pen.lineTo(3, 12); pen.lineTo(13, 2)
            pen.lineTo(16, 5); pen.lineTo(6, 15); pen.closePath()
            pen.moveTo(11, 4); pen.lineTo(14, 7)
            break
        case "back":
            pen.moveTo(11, 5); pen.lineTo(7, 9); pen.lineTo(11, 13)
            break
        case "up":
            pen.moveTo(3, 9); pen.lineTo(9, 3); pen.lineTo(15, 9)
            pen.moveTo(9, 3); pen.lineTo(9, 16)
            break
        case "trash":
            pen.moveTo(2, 5); pen.lineTo(16, 5)
            pen.moveTo(7, 2); pen.lineTo(11, 2)
            pen.moveTo(4, 5); pen.lineTo(5, 16); pen.lineTo(13, 16); pen.lineTo(14, 5)
            pen.moveTo(7, 8); pen.lineTo(7.5, 13)
            pen.moveTo(11, 8); pen.lineTo(10.5, 13)
            break
        case "clipboard":
            pen.moveTo(6, 3.5)
            pen.lineTo(3, 3.5)
            pen.lineTo(3, 16)
            pen.lineTo(15, 16)
            pen.lineTo(15, 3.5)
            pen.lineTo(12, 3.5)
            pen.roundedRect(6, 1.5, 6, 4, 1.5, 1.5)
            pen.moveTo(6, 9); pen.lineTo(12, 9)
            pen.moveTo(6, 12); pen.lineTo(10, 12)
            break
        case "disclosure":
            pen.moveTo(7, 5); pen.lineTo(11, 9); pen.lineTo(7, 13)
            break
        case "more":
            pen.fillStyle = ink
            for (const x of [4, 9, 14]) {
                pen.beginPath()
                pen.arc(x, 9, 1.35, 0, 2 * Math.PI)
                pen.fill()
            }
            return
        case "zoom_in":
        case "zoom_out":
        case "actual_size":
        case "search":
            pen.lineWidth = 1.65
            pen.arc(7.5, 7.5, 5.1, 0, 2 * Math.PI)
            pen.moveTo(11.4, 11.4)
            pen.lineTo(15.5, 15.5)
            if (glyph === "zoom_in" || glyph === "zoom_out") {
                pen.moveTo(5.3, 7.5)
                pen.lineTo(9.7, 7.5)
                if (glyph === "zoom_in") {
                    pen.moveTo(7.5, 5.3)
                    pen.lineTo(7.5, 9.7)
                }
            } else if (glyph === "actual_size") {
                pen.moveTo(6.5, 6.3)
                pen.lineTo(7.8, 5.4)
                pen.lineTo(7.8, 9.6)
            }
            break
        case "desktops":
            pen.rect(2.5, 3.5, 5, 4)
            pen.rect(10.5, 3.5, 5, 4)
            pen.rect(2.5, 10.5, 5, 4)
            pen.rect(10.5, 10.5, 5, 4)
            break
        case "application_overview":
        case "windows":
            pen.rect(2.5, 6.5, 10, 8)
            pen.moveTo(5.5, 4)
            pen.lineTo(15.5, 4)
            pen.lineTo(15.5, 11.5)
            break
        case "new_window":
        case "activate":
            pen.roundedRect(2, 3, 14, 12, 2, 2)
            pen.moveTo(2, 6.5); pen.lineTo(16, 6.5)
            if (glyph === "new_window") {
                pen.moveTo(9, 9); pen.lineTo(9, 13); pen.moveTo(7, 11); pen.lineTo(11, 11)
            }
            break
        case "move_window_here":
        case "move_application_here":
        case "move_window_to_workspace":
            pen.roundedRect(1.5, 3, 15, 12, 2, 2)
            pen.moveTo(5, 9); pen.lineTo(13, 9)
            pen.moveTo(10, 6); pen.lineTo(13, 9); pen.lineTo(10, 12)
            break
        case "minimize_application":
        case "restore_application":
            pen.roundedRect(1.5, 5.5, 11, 10, 1.5, 1.5)
            pen.moveTo(5, 3); pen.lineTo(16, 3); pen.lineTo(16, 12)
            pen.moveTo(4.5, 10.5); pen.lineTo(9.5, 10.5)
            if (glyph === "restore_application") {
                pen.moveTo(7, 8); pen.lineTo(7, 13)
            }
            break
        case "minimize":
            pen.arc(9, 9, 7, 0, Math.PI * 2)
            pen.moveTo(5.5, 9); pen.lineTo(12.5, 9)
            break
        case "maximize":
            pen.roundedRect(1.5, 2.5, 15, 13, 2, 2)
            pen.fillStyle = ink
            pen.fillRect(4, 5, 10, 8)
            break
        case "unmaximize":
        case "untile":
            pen.roundedRect(2, 6, 10, 10, 1.5, 1.5)
            pen.moveTo(6, 4); pen.lineTo(6, 2); pen.lineTo(16, 2)
            pen.lineTo(16, 12); pen.lineTo(14, 12)
            break
        case "fullscreen":
        case "unfullscreen":
            for (let side = 0; side < 2; ++side) {
                pen.moveTo(3, 8)
                if (glyph === "fullscreen") {
                    pen.lineTo(3, 3); pen.lineTo(8, 3)
                } else {
                    pen.lineTo(8, 8); pen.lineTo(8, 3)
                }
                pen.moveTo(3, 3); pen.lineTo(8, 8)
                pen.translate(18, 18); pen.rotate(Math.PI)
            }
            break
        case "center":
            pen.roundedRect(1.5, 2.5, 15, 13, 2, 2)
            pen.roundedRect(5.5, 6.5, 7, 5, 1, 1)
            break
        case "move_to_other_display":
            pen.roundedRect(1.5, 2.5, 15, 11, 1.5, 1.5)
            pen.moveTo(6, 16); pen.lineTo(12, 16)
            pen.moveTo(5.5, 8); pen.lineTo(12.5, 8)
            pen.moveTo(10, 5.5); pen.lineTo(12.5, 8); pen.lineTo(10, 10.5)
            break
        case "disclose":
            pen.moveTo(7, 5); pen.lineTo(11, 9); pen.lineTo(7, 13)
            break
        case "dismiss":
            pen.moveTo(5, 5); pen.lineTo(13, 13)
            pen.moveTo(13, 5); pen.lineTo(5, 13)
            break
        case "close":
            pen.arc(9, 9, 7, 0, Math.PI * 2)
            pen.moveTo(6.5, 6.5); pen.lineTo(11.5, 11.5)
            pen.moveTo(11.5, 6.5); pen.lineTo(6.5, 11.5)
            break
        case "controls":
            pen.fillStyle = ink
            pen.roundedRect(1, 1.5, 16, 6.5, 3.25, 3.25)
            pen.fill()
            pen.globalCompositeOperation = "destination-out"
            pen.beginPath()
            pen.arc(4.5, 4.75, 2.1, 0, 2 * Math.PI)
            pen.fill()
            pen.globalCompositeOperation = "source-over"
            pen.beginPath()
            pen.roundedRect(1.7, 10.5, 14.6, 5.5, 2.75, 2.75)
            pen.stroke()
            pen.beginPath()
            pen.arc(13.3, 13.25, 1.65, 0, 2 * Math.PI)
            pen.fill()
            return
        case "notifications":
            if (quiet) {
                // The cutout is transparent on both solid and glass panels.
                pen.fillStyle = ink
                pen.moveTo(8, 1.5)
                pen.bezierCurveTo(-1, 3, 0, 16.5, 9, 16.5)
                pen.bezierCurveTo(12.5, 16.5, 15.5, 14, 16.5, 10.5)
                pen.bezierCurveTo(10.5, 13, 5.5, 7.5, 8, 1.5)
                pen.closePath()
                pen.fill()
                return
            }
            pen.lineWidth = 1.7
            pen.moveTo(3, 13)
            pen.quadraticCurveTo(4.5, 11, 4.5, 8)
            pen.bezierCurveTo(4.5, 1, 13.5, 1, 13.5, 8)
            pen.quadraticCurveTo(13.5, 11, 15, 13)
            pen.closePath()
            if (filledBell) {
                pen.fillStyle = ink
                pen.fill()
            }
            pen.moveTo(9, 2.5)
            pen.lineTo(9, 1.5)
            pen.moveTo(7.5, 15.5)
            pen.quadraticCurveTo(9, 17, 10.5, 15.5)
            break
        }
        pen.stroke()
    }
}
