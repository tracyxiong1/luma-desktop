import QtQuick
import QtQuick.Window

Window {
    id: backgroundWindow
    required property var bridge
    title: "Luma Desktop Background"
    transientParent: null
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
    width: Math.max(1, bridge.outputWidth)
    height: Math.max(1, bridge.outputHeight)
    property bool imageAvailable: false
    visible: bridge.ready && (imageAvailable || desktopCalendar.shown)
    color: "#1a1a1a"

    Image {
        id: image
        anchors.fill: parent
        source: wallpaper.source
        asynchronous: true
        cache: false
        retainWhileLoading: true
        fillMode: Image.PreserveAspectCrop
        onStatusChanged: {
            if (status === Image.Ready) backgroundWindow.imageAvailable = true
            else if (status === Image.Null || status === Image.Error) backgroundWindow.imageAvailable = false
        }
    }

    DesktopCalendar {
        id: calendarWidget
        x: 16
        y: 42
        visible: backgroundWindow.visible && desktopCalendar.shown
        onVisibleChanged: Qt.callLater(backgroundWindow.recordCalendar)
        onHeightChanged: Qt.callLater(backgroundWindow.recordCalendar)
    }

    function recordCalendar() { bridge.recordDesktopCalendarUi(calendarWidget.diagnostics()) }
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
