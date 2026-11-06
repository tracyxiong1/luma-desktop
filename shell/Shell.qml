import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    id: shellWindow
    visible: desktop.ready
    width: 520
    height: 88
    title: "Luma"
    color: "transparent"
    readonly property var switcherState: desktop.switcher
    readonly property int selectedIndex: {
        for (let i = 0; i < switcherState.entries.length; ++i) {
            if (switcherState.entries[i].id === switcherState.selected) return i
        }
        return -1
    }
    readonly property var selectedEntry: selectedIndex >= 0 ? switcherState.entries[selectedIndex] : ({})
    function buttonGeometry(button, shown) {
        const point = button.mapToItem(shellWindow.contentItem, 0, 0)
        return {x: point.x, y: point.y, width: button.width, height: button.height,
                visible: shown && button.visible, enabled: button.enabled}
    }
    function recordSwitcherUi() {
        const dockButtons = []
        for (let i = 0; i < dockRepeater.count; ++i) {
            const item = dockRepeater.itemAt(i)
            if (item) dockButtons.push({application: item.applicationInfo.application_id,
                window_count: item.applicationInfo.window_count,
                geometry: buttonGeometry(item, !switcherState.active)})
        }
        desktop.recordSwitcherUi({active: switcherState.active, mode: switcherState.mode,
            generation: switcherState.generation, selected: switcherState.selected,
            name: selectedEntry.name || "", position: selectedIndex + 1,
            count: switcherState.entries.length, truncated: switcherState.truncated,
            scopeText: switcherScope.text, dock_buttons: dockButtons,
            dock_area: buttonGeometry(dockApplications, !switcherState.active),
            buttons: {launcher: buttonGeometry(launcherButton, true),
                apps: buttonGeometry(switchApps, !switcherState.active),
                windows: buttonGeometry(switchWindows, !switcherState.active),
                previous: buttonGeometry(switchPrevious, switcherState.active),
                next: buttonGeometry(switchNext, switcherState.active),
                confirm: buttonGeometry(switchConfirm, switcherState.active),
                cancel: buttonGeometry(switchCancel, switcherState.active)}})
    }
    onSwitcherStateChanged: {
        if (switcherState.active && applicationDirectory) applicationDirectory.close()
    }
    // Publish hit targets only after Qt has polished and presented this layout.
    onFrameSwapped: recordSwitcherUi()

    component SwitcherButton: Button {
        Layout.preferredHeight: 54
        Layout.preferredWidth: 32
        focusPolicy: Qt.NoFocus
        padding: 0
        property var pressedGeneration: 0
        property var pressedSelection: null
        onPressed: {
            pressedGeneration = shellWindow.switcherState.generation
            pressedSelection = shellWindow.switcherState.selected
        }
    }
    Rectangle {
        anchors.fill: parent
        radius: 22
        color: "#e8edf4"
        border.color: "#c6d1e0"
        RowLayout {
            anchors.fill: parent
            anchors.margins: 16
            spacing: 16
            Button {
                id: launcherButton
                Layout.preferredWidth: 54
                Layout.preferredHeight: 54
                text: "L"
                Accessible.name: shellWindow.switcherState.active ? "Cancel window switcher" : "Applications"
                Accessible.description: shellWindow.switcherState.active ? "Return to the desktop without switching" : "Find and launch applications"
                font.pixelSize: 32
                background: Rectangle { radius: 16; color: launcherButton.down ? "#364dba" : "#5067da" }
                contentItem: Text { text: launcherButton.text; color: "white"; font: launcherButton.font; horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter }
                onClicked: {
                    if (shellWindow.switcherState.active)
                        desktop.cancelSwitcher(shellWindow.switcherState.generation)
                    else
                        applicationDirectory.open()
                }
                Popup {
                    id: applicationDirectory
                    readonly property string title: "Applications"
                    Accessible.name: title
                    parent: launcherButton
                    popupType: Popup.Window
                    width: 480
                    height: Math.min(484, desktop.outputHeight - 128)
                    x: 0
                    y: -height - 8
                    padding: 16
                    focus: true
                    property string pendingDesktopId: ""
                    property string announcedFailure: ""
                    background: Rectangle { color: "#f4f6fa"; radius: 16; border.color: "#c6d1e0" }
                    onOpened: {
                        pendingDesktopId = ""
                        announcedFailure = ""
                        desktop.directory.popup(true)
                        desktop.directory.refresh()
                        applicationSearch.forceActiveFocus()
                    }
                    onClosed: desktop.directory.popup(false)
                    function launch(entry) {
                        if (!desktop.directory.ready) return
                        pendingDesktopId = entry.desktop_id
                        desktop.launchApplication(entry.desktop_id)
                        if (entry.state === "running" && entry.application_ids.length > 0)
                            close()
                    }
                    Connections {
                        target: desktop.directory
                        function onLaunchMapped(desktopId) {
                            if (applicationDirectory.visible && applicationDirectory.pendingDesktopId === desktopId)
                                applicationDirectory.close()
                        }
                    }
                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 10
                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                text: applicationDirectory.title
                                Layout.fillWidth: true
                                font.pixelSize: 22
                                font.bold: true
                                color: "#1f2c42"
                                Accessible.ignored: true
                            }
                            ToolButton {
                                id: directoryClose
                                text: "×"
                                font.pixelSize: 22
                                Accessible.name: "Close applications"
                                Accessible.description: "Return to the previous application"
                                onClicked: applicationDirectory.close()
                                Keys.onTabPressed: applicationSearch.forceActiveFocus()
                                Keys.onBacktabPressed: applicationList.focusResult(applicationList.currentIndex)
                            }
                        }
                        TextField {
                            id: applicationSearch
                            Layout.fillWidth: true
                            placeholderText: "Search applications"
                            Accessible.name: "Search applications"
                            selectByMouse: true
                            onTextChanged: {
                                desktop.directory.search(text)
                                applicationList.currentIndex = applicationList.count > 0 ? 0 : -1
                            }
                            onAccepted: {
                                if (applicationList.currentItem)
                                    applicationList.currentItem.trigger()
                            }
                            Keys.onDownPressed: applicationList.focusResult(0)
                            Keys.onTabPressed: {
                                if (applicationList.count > 0)
                                    applicationList.focusResult(applicationList.currentIndex)
                                else
                                    directoryClose.forceActiveFocus()
                            }
                            Keys.onBacktabPressed: directoryClose.forceActiveFocus()
                        }
                        ListView {
                            id: applicationList
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            model: desktop.directory.model
                            clip: true
                            spacing: 4
                            currentIndex: count > 0 ? 0 : -1
                            keyNavigationEnabled: false
                            Accessible.role: Accessible.List
                            Accessible.name: "Application results"
                            Accessible.description: catalogStatus.text
                            ScrollBar.vertical: ScrollBar {}
                            function focusResult(index) {
                                if (count === 0) {
                                    applicationSearch.forceActiveFocus()
                                    return
                                }
                                currentIndex = Math.max(0, Math.min(index, count - 1))
                                positionViewAtIndex(currentIndex, ListView.Contain)
                                forceActiveFocus()
                                if (currentItem) currentItem.forceActiveFocus()
                            }
                            onCurrentItemChanged: {
                                if (activeFocus && currentItem && applicationDirectory.visible)
                                    currentItem.forceActiveFocus()
                            }
                            function previousResult() {
                                if (currentIndex <= 0) applicationSearch.forceActiveFocus()
                                else focusResult(currentIndex - 1)
                            }
                            Keys.onDownPressed: focusResult(currentIndex + 1)
                            Keys.onUpPressed: previousResult()
                            Keys.onPressed: event => {
                                if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                    focusResult(event.key === Qt.Key_Home ? 0 : count - 1)
                                    event.accepted = true
                                }
                            }
                            Keys.onTabPressed: directoryClose.forceActiveFocus()
                            Keys.onBacktabPressed: applicationSearch.forceActiveFocus()
                            Keys.onReturnPressed: {
                                if (currentItem) currentItem.trigger()
                            }
                            Keys.onEnterPressed: {
                                if (currentItem) currentItem.trigger()
                            }
                            delegate: ItemDelegate {
                                id: applicationResult
                                required property var catalogInfo
                                required property int index
                                readonly property string actionText: catalogInfo.state === "failed" ? "Retry"
                                    : catalogInfo.state === "running" ? "Show"
                                    : catalogInfo.state === "starting" ? "Starting…"
                                    : catalogInfo.state === "running_no_window" ? "Running" : "Open"
                                readonly property string detailText: catalogInfo.detail || catalogInfo.comment || catalogInfo.desktop_id
                                readonly property string actionDescription: actionText + ". " + detailText
                                width: ListView.view.width
                                height: 62
                                enabled: desktop.directory.ready
                                focus: ListView.isCurrentItem
                                highlighted: activeFocus
                                Accessible.role: Accessible.ListItem
                                Accessible.name: catalogInfo.name
                                Accessible.description: actionDescription
                                Accessible.focusable: enabled
                                Accessible.focused: activeFocus
                                Accessible.selectable: true
                                Accessible.selected: ListView.isCurrentItem
                                Accessible.onPressAction: trigger()
                                function trigger() {
                                    if (!enabled || !applicationDirectory.opened) return
                                    applicationList.currentIndex = index
                                    applicationList.positionViewAtIndex(index, ListView.Contain)
                                    forceActiveFocus()
                                    applicationDirectory.launch(catalogInfo)
                                }
                                onActiveFocusChanged: {
                                    if (activeFocus) applicationList.currentIndex = index
                                }
                                function announceFailure() {
                                    if (!applicationDirectory.visible || !catalogInfo
                                            || catalogInfo.state !== "failed"
                                            || applicationDirectory.pendingDesktopId !== catalogInfo.desktop_id)
                                        return
                                    const key = catalogInfo.instance + ":" + catalogInfo.detail
                                    if (applicationDirectory.announcedFailure !== key) {
                                        applicationDirectory.announcedFailure = key
                                        // catalogInfo changed before its derived bindings settle.
                                        Accessible.announce(catalogInfo.name + ". Retry. "
                                            + (catalogInfo.detail || catalogInfo.comment || catalogInfo.desktop_id), Accessible.Assertive)
                                    }
                                }
                                onCatalogInfoChanged: announceFailure()
                                onClicked: trigger()
                                Keys.onDownPressed: applicationList.focusResult(index + 1)
                                Keys.onUpPressed: applicationList.previousResult()
                                Keys.onPressed: event => {
                                    if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                        applicationList.focusResult(event.key === Qt.Key_Home ? 0 : applicationList.count - 1)
                                        event.accepted = true
                                    }
                                }
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: applicationSearch.forceActiveFocus()
                                Keys.onReturnPressed: trigger()
                                Keys.onEnterPressed: trigger()
                                contentItem: RowLayout {
                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: 2
                                        Label { text: catalogInfo.name; Layout.fillWidth: true; elide: Text.ElideRight; color: "#1f2c42"; font.pixelSize: 16; Accessible.ignored: true }
                                        Label {
                                            text: applicationResult.detailText
                                            Layout.fillWidth: true
                                            elide: Text.ElideRight
                                            color: catalogInfo.state === "failed" ? "#ac2941" : "#506078"
                                            font.pixelSize: 12
                                            Accessible.ignored: true
                                        }
                                    }
                                    Label {
                                        text: applicationResult.actionText
                                        color: "#364dba"
                                        font.pixelSize: 13
                                        Accessible.ignored: true
                                    }
                                }
                            }
                            Label { anchors.centerIn: parent; visible: desktop.directory.count === 0; text: "No applications found"; color: "#506078"; Accessible.ignored: true }
                        }
                        Label {
                            id: catalogStatus
                            Layout.fillWidth: true
                            text: desktop.directory.message || (desktop.directory.count === 0
                                ? "No applications found" : desktop.directory.count + (desktop.directory.count === 1 ? " application" : " applications"))
                            wrapMode: Text.Wrap
                            color: desktop.directory.message ? "#ac2941" : "#506078"
                            font.pixelSize: 12
                            Accessible.focusable: false
                            onTextChanged: {
                                if (applicationDirectory.visible && text)
                                    Accessible.announce(text, Accessible.Polite)
                            }
                        }
                    }
                }
            }
            ColumnLayout {
                visible: !shellWindow.switcherState.active
                Layout.minimumWidth: 58
                Layout.preferredWidth: 58
                Layout.maximumWidth: 58
                Layout.preferredHeight: 54
                spacing: 4
                Button {
                    id: switchApps
                    Layout.fillWidth: true
                    Layout.preferredHeight: 25
                    text: "Apps"
                    font.pixelSize: 11
                    padding: 0
                    focusPolicy: Qt.NoFocus
                    Accessible.name: "Switch applications"
                    Accessible.description: "Preview recently used applications"
                    onClicked: desktop.startSwitcher("applications")
                }
                Button {
                    id: switchWindows
                    Layout.fillWidth: true
                    Layout.preferredHeight: 25
                    text: "Windows"
                    font.pixelSize: 11
                    padding: 0
                    focusPolicy: Qt.NoFocus
                    Accessible.name: "Switch windows in current application"
                    Accessible.description: "Preview windows belonging to the active application"
                    onClicked: desktop.startSwitcher("windows")
                }
            }
            Flickable {
                id: dockApplications
                visible: !shellWindow.switcherState.active
                Layout.fillWidth: true
                Layout.fillHeight: true
                contentWidth: apps.width
                contentHeight: height
                clip: true
                Row {
                    id: apps
                    height: parent.height
                    spacing: 8
                    Repeater {
                        id: dockRepeater
                        model: desktop.applications
                        Item {
                            id: applicationEntry
                            required property var applicationInfo
                            required property string applicationTarget
                            height: 54
                            width: 120
                            Button {
                                id: applicationButton
                                anchors.fill: parent
                                anchors.rightMargin: windowChooser.visible ? windowChooser.width : 0
                                text: (applicationInfo.launch_state === "starting" ? "… " : applicationInfo.launch_state === "failed" ? "! " : applicationInfo.minimized ? "↙ " : "") + applicationInfo.name
                                Accessible.name: (applicationInfo.minimized ? "Restore " : "Activate ") + applicationInfo.name
                                Accessible.description: applicationInfo.window_count > 0 ? applicationInfo.window_count + " windows. Press Down to choose a window." : applicationInfo.detail
                                highlighted: applicationInfo.active
                                property string activationHandle: ""
                                property bool directoryPress: false
                                property string pressedDirectoryName: ""
                                Keys.priority: Keys.BeforeItem
                                // Repeat releases must not complete or cancel
                                // the original physical Space gesture.
                                Keys.onPressed: event => {
                                    event.accepted = event.key === Qt.Key_Space && event.isAutoRepeat
                                }
                                Keys.onReleased: event => {
                                    event.accepted = event.key === Qt.Key_Space && event.isAutoRepeat
                                }
                                function cancelActivation() {
                                    if (activationHandle.length)
                                        desktop.cancelDockActivation(activationHandle)
                                    activationHandle = ""
                                    directoryPress = false
                                    pressedDirectoryName = ""
                                }
                                // This explicit adapter overrides Qt's default
                                // accessiblePressAction. Missing clicked origin
                                // never selects the native accessibility actor.
                                Accessible.onPressAction: {
                                    cancelActivation()
                                    if (applicationTarget.length)
                                        desktop.activateDockAccessible(applicationTarget)
                                    else {
                                        applicationSearch.text = applicationInfo.name
                                        applicationDirectory.open()
                                    }
                                }
                                contentItem: Label {
                                    text: applicationButton.text
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    elide: Text.ElideRight
                                }
                                onPressed: {
                                    cancelActivation()
                                    if (applicationTarget.length)
                                        activationHandle = desktop.beginDockActivation(applicationTarget, desktop.captureInput())
                                    else {
                                        directoryPress = true
                                        pressedDirectoryName = applicationInfo.name
                                    }
                                }
                                onClicked: {
                                    const handle = activationHandle
                                    const openDirectory = directoryPress
                                    const directoryName = pressedDirectoryName
                                    activationHandle = ""
                                    directoryPress = false
                                    pressedDirectoryName = ""
                                    if (openDirectory) {
                                        // The directory path is not migrated in
                                        // this slice; its branch was fixed at press.
                                        applicationSearch.text = directoryName
                                        applicationDirectory.open()
                                    } else {
                                        desktop.completeDockActivation(handle, desktop.captureInput())
                                    }
                                }
                                onCanceled: cancelActivation()
                                onVisibleChanged: if (!visible) cancelActivation()
                                onEnabledChanged: if (!enabled) cancelActivation()
                                Component.onDestruction: cancelActivation()
                                onPressAndHold: {
                                    cancelActivation()
                                    if (applicationInfo.window_count > 0) windowsMenu.popup()
                                }
                                Keys.onDownPressed: {
                                    cancelActivation()
                                    if (applicationInfo.window_count > 0) windowsMenu.popup()
                                }
                                Keys.onMenuPressed: {
                                    cancelActivation()
                                    if (applicationInfo.window_count > 0) windowsMenu.popup()
                                }
                                TapHandler {
                                    acceptedButtons: Qt.RightButton
                                    onTapped: {
                                        applicationButton.cancelActivation()
                                        if (applicationInfo.window_count > 0) windowsMenu.popup()
                                    }
                                }
                            }
                            ToolButton {
                                id: windowChooser
                                anchors.right: parent.right
                                height: parent.height
                                width: 28
                                visible: applicationInfo.window_count > 1
                                padding: 0
                                text: applicationInfo.window_count + "▾"
                                contentItem: Label {
                                    text: windowChooser.text
                                    font.pixelSize: 12
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                }
                                Accessible.name: "Choose window for " + applicationInfo.name
                                onClicked: windowsMenu.popup()
                            }
                            Menu {
                                id: windowsMenu
                                parent: applicationEntry
                                popupType: Popup.Window
                                width: 260
                                x: 0
                                y: -height - 8
                                onOpened: currentIndex = -1
                                Instantiator {
                                    model: applicationInfo.windowsModel
                                    delegate: MenuItem {
                                        required property var windowInfo
                                        text: (windowInfo.minimized ? "↙ " : "") + (windowInfo.title || "Untitled window")
                                        Accessible.name: text
                                        onTriggered: desktop.activate(windowInfo.id)
                                    }
                                    onObjectAdded: (index, object) => windowsMenu.insertItem(index, object)
                                    onObjectRemoved: (index, object) => windowsMenu.removeItem(object)
                                }
                            }
                        }
                    }
                }
            }
            RowLayout {
                visible: shellWindow.switcherState.active
                Layout.fillWidth: true
                Layout.preferredHeight: 54
                spacing: 6
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    spacing: 1
                    Label {
                        id: switcherScope
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        font.pixelSize: 11
                        color: "#506078"
                        text: (shellWindow.switcherState.mode === "windows" ? "Windows" : "Applications")
                            + " · " + (shellWindow.selectedIndex + 1) + " / " + shellWindow.switcherState.entries.length
                            + (shellWindow.switcherState.truncated ? " · Recent subset" : "")
                    }
                    Label {
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        font.pixelSize: 16
                        font.bold: true
                        color: "#1f2c42"
                        text: shellWindow.selectedEntry.name || "No window available"
                        Accessible.name: text
                        Accessible.description: switcherScope.text
                    }
                    Label {
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        font.pixelSize: 11
                        color: "#506078"
                        text: shellWindow.selectedEntry.minimized ? "Minimized · restore on switch"
                            : shellWindow.switcherState.keyboard ? "Release Super to switch · Esc to cancel"
                            : "Enter to switch · Esc to cancel"
                    }
                }
                SwitcherButton {
                    id: switchPrevious
                    text: "‹"
                    font.pixelSize: 22
                    enabled: shellWindow.switcherState.entries.length > 1
                    Accessible.name: "Previous switcher item"
                    onClicked: desktop.cycleSwitcher(pressedGeneration, true)
                }
                SwitcherButton {
                    id: switchNext
                    text: "›"
                    font.pixelSize: 22
                    enabled: shellWindow.switcherState.entries.length > 1
                    Accessible.name: "Next switcher item"
                    onClicked: desktop.cycleSwitcher(pressedGeneration, false)
                }
                SwitcherButton {
                    id: switchConfirm
                    Layout.preferredWidth: 58
                    text: "Switch"
                    font.pixelSize: 12
                    enabled: shellWindow.selectedIndex >= 0
                    highlighted: true
                    Accessible.name: "Activate selected switcher item"
                    Accessible.description: shellWindow.selectedEntry.name || ""
                    onClicked: {
                        if (pressedSelection === shellWindow.switcherState.selected)
                            desktop.confirmSwitcher(pressedGeneration)
                    }
                }
                SwitcherButton {
                    id: switchCancel
                    text: "×"
                    font.pixelSize: 20
                    Accessible.name: "Cancel window switcher"
                    onClicked: desktop.cancelSwitcher(pressedGeneration)
                }
            }
        }
    }
}
