import QtQuick
import QtQuick.Shapes

Shape {
    id: symbol
    required property string glyph
    required property color ink
    required property int signalPercent
    width: 18
    height: 18
    Accessible.ignored: true

    // Keep the dot visible for a connected network without a signal reading.
    // A measured zero still lights the inner arc.
    function arcInk(threshold) {
        return signalPercent >= threshold && signalPercent <= 100
            ? ink : Qt.alpha(ink, ink.a * 0.28)
    }
    component SignalStroke: ShapePath {
        fillColor: "transparent"
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        strokeWidth: 2
    }
    SignalStroke {
        strokeColor: symbol.arcInk(67)
        PathSvg { path: symbol.glyph === "wifi" ? "M1.222 6.222A11 11 0 0 1 16.778 6.222" : "" }
    }
    SignalStroke {
        strokeColor: symbol.arcInk(34)
        PathSvg { path: symbol.glyph === "wifi" ? "M3.697 8.697A7.5 7.5 0 0 1 14.303 8.697" : "" }
    }
    SignalStroke {
        strokeColor: symbol.arcInk(0)
        PathSvg { path: symbol.glyph === "wifi" ? "M6.172 11.172A4 4 0 0 1 11.828 11.172" : "" }
    }
    SignalStroke {
        strokeColor: symbol.ink
        strokeWidth: symbol.glyph === "ethernet" ? 1.8 : 2
        PathSvg {
            path: symbol.glyph === "wifi" ? "M8.9 14H9.1"
                : symbol.glyph === "ethernet" ? "M5 4.5L1 9L5 13.5M13 4.5L17 9L13 13.5M6 9H6.1M9 9H9.1M12 9H12.1" : ""
        }
    }
}
