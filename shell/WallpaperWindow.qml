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
    visible: bridge.ready && background &&
             (imageAvailable || (primary && (desktopCalendar.shown || desktopWidgets.rows.length > 0)))
    color: image.backdrop

    Luma.WallpaperImage {
        id: image
        anchors.fill: parent
        customSource: backgroundWindow.background ? backgroundWindow.background.source : ""
        loadImage: !!backgroundWindow.background
        // Decode the bundled first-login JPEG before exposing the shell.
        // User-selected images can be much larger and load off the UI thread.
        asynchronous: !usingDefault
        retainWhileLoading: true
        placement: backgroundWindow.background ? backgroundWindow.background.imageFit : "fill"
        onStatusChanged: {
            if (status === Image.Ready) backgroundWindow.imageAvailable = true
            else if (status === Image.Null || status === Image.Error) backgroundWindow.imageAvailable = false
        }
    }

    // Draw behind widgets on each output without adding an input surface.
    Rectangle {
        anchors.fill: parent
        color: "transparent"
        border.width: 5
        border.color: "#94030a17"
        opacity: backgroundWindow.bridge.workspaces.desktop_shown ? 1 : 0
        Behavior on opacity {
            enabled: !theme.reduceMotion && !backgroundWindow.bridge.headlessPreview
            NumberAnimation { duration: theme.tokens.motion.control; easing.type: Easing.OutCubic }
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: 5
            radius: 12
            color: "transparent"
            border.color: theme.highContrast ? "white" : "#66ffffff"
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

    DesktopWidgets {
        x: 16
        y: calendarWidget.visible ? calendarWidget.y + calendarWidget.height + 8 : 42
        visible: backgroundWindow.primary && desktopWidgets.rows.length > 0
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
