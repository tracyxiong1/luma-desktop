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
    flags: Qt.FramelessWindowHint
    Component.onCompleted: bridge.bindPanelRoot(panel)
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
            active: active, native_focused: bridge.panelRootFocused(panel), desktop_focused: desktopButton.activeFocus, input_transparent: (flags & Qt.WindowTransparentForInput) !== 0,
            desktop_button: {x: desktopButton.x + desktopButton.parent.x, y: desktopButton.y + desktopButton.parent.y, width: desktopButton.width, height: desktopButton.height},
            menu: {visible: desktopMenu.visible, native_focused: bridge.windowMenuFocused(desktopMenu),
                opening: bridge.launchMenuOpening(desktopMenu), actions: desktopMenu.actionSnapshot(panel.contentItem),
                focused_action: desktopMenu.focusedAction}})
    }
    onFrameSwapped: record()
    Connections {
        target: bridge
        function onChanged() { Qt.callLater(panel.record) }
        function onPanelRootEntered(root) {
            if (root === panel) desktopButton.forceActiveFocus(Qt.TabFocusReason)
        }
    }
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
        ToolButton {
            id: desktopButton
            text: "Desktops"
            Layout.fillHeight: true
            Layout.maximumHeight: panel.height
            Accessible.name: "Desktops menu"
            PopupTrigger { id: desktopPress; bridge: panel.bridge }
            onPressed: desktopPress.begin()
            onClicked: desktopMenu.openPair(desktopPress.take(), panel.bridge.capturePopupInput())
            onCanceled: desktopPress.cancel()
            onActiveFocusChanged: { if (!activeFocus) desktopPress.cancel(); panel.record() }
            Keys.onLeftPressed: desktopButton.forceActiveFocus(Qt.TabFocusReason)
            Keys.onRightPressed: desktopButton.forceActiveFocus(Qt.TabFocusReason)
            Keys.onTabPressed: desktopButton.forceActiveFocus(Qt.TabFocusReason)
            Keys.onBacktabPressed: desktopButton.forceActiveFocus(Qt.BacktabFocusReason)
            Accessible.onPressAction: { desktopPress.cancel(); desktopMenu.openAccessible() }
            background: Rectangle { radius: theme.tokens.radius.small; color: (desktopButton.down || desktopButton.visualFocus) ? theme.tokens.colors.selection : desktopButton.hovered ? theme.tokens.colors.panel : theme.tokens.colors.transparent }
            WorkspaceMenu {
                id: desktopMenu
                bridge: panel.bridge
                parent: desktopButton
                explicitPosition: true
                parentPosition: Qt.point(Math.max(0, Math.min(panel.width - width,
                    desktopButton.x + desktopButton.parent.x + desktopButton.width - width)), panel.height)
                height: Math.min(480, panel.bridge.outputHeight - 48)
                onDiagnosticsChanged: Qt.callLater(panel.record)
            }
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
