import QtQuick
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: backgroundWindow
    required property var bridge
    required property var background
    readonly property bool primary: background && background.output.primary
    title: background ? "Luma Desktop Background: " + background.name : "Luma Desktop Background"
    transientParent: null
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
    width: background ? Math.max(1, background.output.width) : 1
    height: background ? Math.max(1, background.output.height) : 1
    property bool imageAvailable: false
    visible: bridge.ready && background && (imageAvailable || (primary && desktopCalendar.shown))
    color: image.backdrop

    Luma.WallpaperImage {
        id: image
        anchors.fill: parent
        source: backgroundWindow.background ? backgroundWindow.background.source : ""
        asynchronous: true
        cache: false
        retainWhileLoading: true
        placement: backgroundWindow.background ? backgroundWindow.background.imageFit : "fill"
        onStatusChanged: {
            if (status === Image.Ready) backgroundWindow.imageAvailable = true
            else if (status === Image.Null || status === Image.Error) backgroundWindow.imageAvailable = false
        }
    }

    DesktopCalendar {
        id: calendarWidget
        x: 16
        y: 42
        visible: backgroundWindow.visible && backgroundWindow.primary && desktopCalendar.shown
        onVisibleChanged: Qt.callLater(backgroundWindow.recordCalendar)
        onHeightChanged: Qt.callLater(backgroundWindow.recordCalendar)
    }

    function recordCalendar() {
        if (primary) bridge.recordDesktopCalendarUi(calendarWidget.diagnostics())
    }
    Connections {
        target: desktopCalendar
        function onChanged() { Qt.callLater(backgroundWindow.recordCalendar) }
    }
    Connections {
        target: theme
        function onChanged() {
            if (calendarWidget.visible) Qt.callLater(backgroundWindow.recordCalendar)
        }
    }
}
