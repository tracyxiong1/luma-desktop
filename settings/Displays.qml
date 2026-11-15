import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    id: window
    title: "System Settings"
    visible: true
    width: 740
    height: 600
    minimumWidth: 580
    minimumHeight: 360
    color: "#f5f5f7"
    readonly property var displayState: displays.model
    function fitToOutput() {
        if (!displayState.ready || visibility !== Window.Windowed) return
        const area = displayState.output.work_area
        if (!area) return
        // Floating windows are not globally resized by an output change.
        // Keep this application's controls reachable on a smaller desktop.
        width = Math.min(width, Math.max(minimumWidth, area.width))
        height = Math.min(height, Math.max(minimumHeight, area.height))
    }
    Connections {
        target: displays
        function onChanged() { window.fitToOutput() }
    }
    function box(item) {
        const p = item.mapToItem(window.contentItem, 0, 0)
        let focused = window.activeFocusItem
        while (focused && focused !== item) focused = focused.parent
        return {x: p.x + window.contentItem.x, y: p.y + window.contentItem.y,
            width: item.width, height: item.height,
            enabled: item.enabled, focused: focused === item}
    }
    function revealFocusedControl() {
        const flick = page.contentItem
        if (!flick || !flick.contentItem) return
        const controls = [desktopWidth, desktopHeight, scaleChoice, resetButton, applyButton]
        const control = controls.find(candidate => {
            let item = window.activeFocusItem
            while (item && item !== candidate) item = item.parent
            return item === candidate
        })
        if (!control) return
        const point = control.mapToItem(flick.contentItem, 0, 0)
        let top = flick.contentY
        if (point.y < top + 8) top = point.y - 8
        else if (point.y + control.height > top + flick.height - 8)
            top = point.y + control.height + 8 - flick.height
        top = Math.max(flick.originY, Math.min(top,
            flick.originY + Math.max(0, flick.contentHeight - flick.height)))
        if (Math.abs(top - flick.contentY) > 0.5) {
            flick.cancelFlick()
            flick.contentY = top
        }
    }
    onActiveFocusItemChanged: Qt.callLater(revealFocusedControl)
    onHeightChanged: Qt.callLater(revealFocusedControl)
    function record() {
        displays.recordUi({width: box(desktopWidth), height: box(desktopHeight),
            scale: box(scaleChoice), apply: box(applyButton), reset: box(resetButton),
            close: box(closeButton), viewport: box(page), window_height: window.height,
            scrolling: page.contentItem.moving, content_y: page.contentItem.contentY,
            native_focused: displays.windowFocused(window),
            focus_item: window.activeFocusItem ? window.activeFocusItem.toString() : ""})
    }
    onFrameSwapped: record()
    header: ToolBar {
        background: Rectangle { color: "#edeef2" }
        RowLayout {
            anchors.fill: parent
            Item {
                Layout.fillWidth: true; Layout.preferredHeight: 38
                Label { anchors.centerIn: parent; text: "System Settings"; font.pixelSize: 13 }
                DragHandler { onActiveChanged: if (active) window.startSystemMove() }
            }
            ToolButton { text: "−"; Accessible.name: "Minimize System Settings"; onClicked: window.showMinimized() }
            ToolButton { id: closeButton; text: "×"; Accessible.name: "Close System Settings"; onClicked: window.close() }
        }
    }
    RowLayout {
        anchors.fill: parent
        spacing: 0
        Rectangle {
            Layout.fillHeight: true
            Layout.preferredWidth: 160
            color: "#e9eaf0"
            ColumnLayout {
                anchors { fill: parent; margins: 16 }
                spacing: 16
                Label { text: "System Settings"; font.pixelSize: 15; font.bold: true }
                Rectangle {
                    Layout.fillWidth: true
                    height: 38
                    radius: 8
                    color: "#d8def0"
                    Row {
                        anchors { verticalCenter: parent.verticalCenter; left: parent.left; leftMargin: 10 }
                        spacing: 8
                        Label { text: "▣"; color: "#3568d4"; font.pixelSize: 19 }
                        Label { text: "Displays"; font.pixelSize: 14; anchors.verticalCenter: parent.verticalCenter }
                    }
                    Accessible.role: Accessible.ListItem
                    Accessible.name: "Displays"
                    Accessible.selected: true
                }
                Item { Layout.fillHeight: true }
            }
        }
        ScrollView {
            id: page
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            clip: true
            ColumnLayout {
                width: page.availableWidth
                spacing: 20
                Item { Layout.preferredHeight: 4 }
                Label { text: "Displays"; font.pixelSize: 26; font.bold: true; Layout.leftMargin: 24 }
                Rectangle {
                    Layout.fillWidth: true
                    Layout.leftMargin: 24; Layout.rightMargin: 24
                    implicitHeight: 148
                    radius: 12
                    color: "white"
                    border.color: "#dedfe5"
                    Column {
                        anchors.centerIn: parent
                        spacing: 8
                        Rectangle {
                            width: 114; height: 72; radius: 6
                            color: "#dce7ff"; border { width: 4; color: "#697589" }
                            anchors.horizontalCenter: parent.horizontalCenter
                            Rectangle {
                                width: 48; height: 4; radius: 2; color: "#697589"
                                anchors { top: parent.bottom; topMargin: 5; horizontalCenter: parent.horizontalCenter }
                            }
                        }
                        Label {
                            anchors.horizontalCenter: parent.horizontalCenter
                            text: window.displayState.ready ? window.displayState.output.width + " × " + window.displayState.output.height + " · "
                                + Math.round(window.displayState.output.scale * 100) + "%" : "Connecting…"
                            font.pixelSize: 14
                        }
                        Label {
                            anchors.horizontalCenter: parent.horizontalCenter
                            text: window.displayState.ready ? window.displayState.output.physical_width + " × " + window.displayState.output.physical_height + " rendered pixels" : ""
                            color: "#626875"; font.pixelSize: 12
                        }
                    }
                }
                GridLayout {
                    columns: 2
                    Layout.fillWidth: true
                    Layout.leftMargin: 24; Layout.rightMargin: 24
                    columnSpacing: 16; rowSpacing: 14
                    Label { text: "Desktop width" }
                    SpinBox {
                        id: desktopWidth
                        Layout.fillWidth: true
                        from: 640; to: Math.max(640, window.displayState.max_width); stepSize: 4; editable: true
                        value: window.displayState.draft.width
                        enabled: window.displayState.can_edit
                        Component.onCompleted: displays.watchEditor(contentItem)
                        Accessible.name: "Desktop width"
                        onValueChanged: {
                            if (value !== window.displayState.draft.width)
                                displays.edit(value, window.displayState.draft.height, window.displayState.draft.scale)
                        }
                    }
                    Label { text: "Desktop height" }
                    SpinBox {
                        id: desktopHeight
                        Layout.fillWidth: true
                        from: 480; to: Math.max(480, window.displayState.max_height); stepSize: 4; editable: true
                        value: window.displayState.draft.height
                        enabled: window.displayState.can_edit
                        Component.onCompleted: displays.watchEditor(contentItem)
                        Accessible.name: "Desktop height"
                        onValueChanged: {
                            if (value !== window.displayState.draft.height)
                                displays.edit(window.displayState.draft.width, value, window.displayState.draft.scale)
                        }
                    }
                    Label { text: "Scale" }
                    ComboBox {
                        id: scaleChoice
                        Layout.fillWidth: true
                        model: window.displayState.supported_scales.map(value => Math.round(value*100) + "%")
                        currentIndex: window.displayState.supported_scales.indexOf(window.displayState.draft.scale)
                        enabled: window.displayState.can_edit
                        Accessible.name: "Display scale"
                        Accessible.onPressAction: if (enabled) popup.open()
                        onActivated: displays.edit(window.displayState.draft.width, window.displayState.draft.height, window.displayState.supported_scales[index])
                    }
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: 24; Layout.rightMargin: 24
                    wrapMode: Text.WordWrap
                    font.pixelSize: 12
                    color: "#626875"
                    text: "Larger scale makes text and controls easier to read. Changes apply to this desktop session."
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: 24; Layout.rightMargin: 24
                    wrapMode: Text.WordWrap
                    text: window.displayState.message
                    color: window.displayState.error ? "#ae2d35" : "#4d586d"
                    Accessible.role: Accessible.AlertMessage
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: 24; Layout.rightMargin: 24
                    Item { Layout.fillWidth: true }
                    BusyIndicator { running: window.displayState.busy; visible: running; implicitWidth: 28; implicitHeight: 28 }
                    Button {
                        id: resetButton
                        text: "Reset"
                        enabled: window.displayState.can_edit && (window.displayState.dirty || window.displayState.error)
                        onClicked: displays.reset()
                    }
                    Button { id: applyButton; text: "Apply"; highlighted: true; enabled: window.displayState.can_apply; onClicked: displays.apply() }
                }
                Item { Layout.preferredHeight: 8 }
            }
        }
    }
}
