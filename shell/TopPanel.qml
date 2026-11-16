import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts

Window {
    id: panel
    required property var bridge
    visible: bridge.ready
    transientParent: null
    width: bridge.outputWidth
    height: 28
    title: "Luma Menu Bar"
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
    color: theme.tokens.colors.header
    property string clockText: Qt.formatDateTime(new Date(), width < 720 ? "HH:mm" : "ddd HH:mm")
    function refreshClock() { clockText = Qt.formatDateTime(new Date(), width < 720 ? "HH:mm" : "ddd HH:mm") }
    onWidthChanged: refreshClock()
    Timer { interval: 1000; running: panel.visible; repeat: true; onTriggered: panel.refreshClock() }
    function record() {
        const app = currentApp.mapToItem(panel.contentItem, 0, 0)
        const clock = timeLabel.mapToItem(panel.contentItem, 0, 0)
        bridge.recordTopPanel({width: width, height: height, name: currentApp.text,
            window: bridge.menuInfo.window, truncated: currentApp.truncated, clock: clockText, compact: width < 720,
            application_geometry: {x: app.x, width: currentApp.width},
            clock_geometry: {x: clock.x, width: timeLabel.width},
            active: active, input_transparent: true})
    }
    onFrameSwapped: record()
    Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 1; color: theme.tokens.colors.border }
    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: theme.tokens.space.section
        anchors.rightMargin: theme.tokens.space.section
        spacing: theme.tokens.space.section
        Label { text: "L"; font.bold: true; color: theme.tokens.colors.text; Accessible.name: "Luma" }
        Label {
            id: currentApp
            Layout.fillWidth: true
            text: panel.bridge.menuInfo.name
            textFormat: Text.PlainText
            elide: Text.ElideRight
            font.bold: true
            color: theme.tokens.colors.text
            Accessible.name: "Current application: " + text
        }
        Label {
            visible: panel.width >= 720
            text: "Desktop " + panel.bridge.menuInfo.desktop
            textFormat: Text.PlainText
            color: theme.tokens.colors.muted
        }
        Label {
            id: timeLabel
            text: panel.clockText
            color: theme.tokens.colors.text
            Accessible.name: "Time: " + text
        }
    }
}
