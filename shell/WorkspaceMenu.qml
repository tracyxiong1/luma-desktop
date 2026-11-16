import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Popup {
    id: menu
    required property var bridge
    property bool explicitPosition: false
    property point parentPosition: Qt.point(0, 0)
    popupType: Popup.Window
    property bool navigationEnabled: false
    property bool alternatePage: false
    property Component alternateContent: null
    property string alternateTitle: "Window"
    readonly property string title: alternatePage ? alternateTitle : "Desktops"
    signal navigate(int direction)
    function handleMenuKey(event) {
        if (!navigationEnabled || (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) return false
        if (event.key !== Qt.Key_Left && event.key !== Qt.Key_Right) return false
        event.accepted = true
        if (!pendingAction.length) navigate(event.key === Qt.Key_Left ? -1 : 1)
        return true
    }
    function focusEntry() {
        if (!visible) return
        if (alternatePage) {
            if (alternateLoader.item) alternateLoader.item.focusEntry()
        } else if (newDesktop.enabled) newDesktop.forceActiveFocus()
        else if (desktopRows.itemAt(0)) desktopRows.itemAt(0).focusEntry()
    }
    onAlternatePageChanged: {
        focusedItem = null
        Qt.callLater(focusEntry)
        diagnosticsChanged()
    }
    width: 360
    height: Math.min(480, bridge.outputHeight - 128)
    padding: theme.tokens.space.xl
    focus: true
    readonly property var nativeMenuWindow: menuScroll.Window.window
    property Item focusedItem: null
    signal diagnosticsChanged()
    readonly property string focusedAction: focusedItem ? (focusedItem.Accessible.name || focusedItem.text || "") : ""
    readonly property bool focusedVisible: {
        if (!focusedItem || !visible) return false
        const flick = menuScroll.contentItem
        const at = focusedItem.mapToItem(flick.contentItem, 0, 0)
        return at.y >= flick.contentY && at.y + focusedItem.height <= flick.contentY + flick.height
    }
    function actionSnapshot(root) {
        if (!visible) return []
        const result = []
        function visit(item) {
            if (item.operation !== undefined && item.visible) {
                const point = item.mapToItem(root, 0, 0)
                const at = item.mapToItem(menuScroll, 0, 0)
                result.push({name: item.Accessible.name || item.text, window: item.windowTarget || "", enabled: item.enabled,
                    visible: at.y >= 0 && at.y + item.height <= menuScroll.availableHeight,
                    geometry: {x: point.x, y: point.y, width: item.width, height: item.height}})
            }
            for (const child of item.children) visit(child)
        }
        visit(menuScroll)
        return result
    }
    property string openingRevision: ""
    readonly property bool currentOpening: visible && openingRevision === bridge.workspaces.revision
    property string pendingAction: ""
    property string actionError: ""
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    Component.onCompleted: bridge.registerPopup(menu)
    function openPair(press, release) {
        if (bridge.beginPopupInput(menu, 0, press, release)) open()
    }
    function openKey() { if (bridge.beginPopupInput(menu, 1, bridge.capturePopupInput(), "")) open() }
    function openAccessible() { if (bridge.beginPopupAccessible(menu)) open() }
    onOpened: {
        openingRevision = bridge.workspaces.revision || ""
        pendingAction = ""; actionError = ""
        focusEntry()
    }
    onClosed: openingRevision = ""
    function revealFocus() {
        if (!visible || !focusedItem) return
        const flick = menuScroll.contentItem
        let parent = focusedItem
        while (parent && parent !== flick.contentItem) parent = parent.parent
        if (!parent) return
        const at = focusedItem.mapToItem(flick.contentItem, 0, 0)
        let top = flick.contentY
        if (at.y < top + 8) top = at.y - 8
        else if (at.y + focusedItem.height > top + flick.height - 8)
            top = at.y + focusedItem.height + 8 - flick.height
        flick.cancelFlick()
        flick.contentY = Math.max(flick.originY, Math.min(top,
            flick.originY + Math.max(0, flick.contentHeight - flick.height)))
        diagnosticsChanged()
    }
    onFocusedItemChanged: { Qt.callLater(revealFocus); diagnosticsChanged() }
    onHeightChanged: Qt.callLater(revealFocus)
    background: Rectangle { radius: theme.tokens.radius.large; color: theme.tokens.colors.panel; border.color: theme.tokens.colors.border }
    Connections {
        target: menu.bridge
        function onWorkspaceActionFinished(id, accepted, reason) {
            if (id !== menu.pendingAction) return
            menu.pendingAction = ""
            if (accepted) menu.close()
            else menu.actionError = reason || "Desktop change did not finish."
        }
    }
    component DesktopAction: Button {
        id: desktopAction
        required property string operation
        property string destination: ""
        property string windowTarget: ""
        property string handle: ""
        Layout.fillWidth: true
        enabled: menu.currentOpening && !menu.pendingAction.length
        function cancel() { if (handle.length) menu.bridge.cancelWorkspaceAction(handle); handle = "" }
        onPressed: {
            cancel()
            handle = menu.bridge.beginWorkspaceAction(operation, destination, windowTarget, menu.bridge.captureInput())
        }
        onClicked: {
            const original = handle
            handle = ""
            menu.pendingAction = original.length ? menu.bridge.completeWorkspaceAction(original, menu.bridge.captureInput()) : ""
            if (!menu.pendingAction.length) menu.actionError = "Desktop changed. Please choose again."
        }
        Accessible.onPressAction: {
            if (!enabled || !visible || !menu.currentOpening) return
            cancel()
            menu.pendingAction = menu.bridge.workspaceAccessible(operation, destination, windowTarget)
            if (!menu.pendingAction.length) menu.actionError = "Desktop change is unavailable."
        }
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => { if (!menu.handleMenuKey(event)) event.accepted = false }
        onCanceled: cancel()
        onVisibleChanged: if (!visible) cancel()
        onEnabledChanged: if (!enabled) cancel()
        onActiveFocusChanged: {
            if (activeFocus) menu.focusedItem = desktopAction
            else { if (menu.focusedItem === desktopAction) menu.focusedItem = null; cancel() }
        }
        onDestinationChanged: cancel()
        onWindowTargetChanged: cancel()
        Component.onDestruction: cancel()
    }
    contentItem: ScrollView {
        id: menuScroll
        Accessible.name: menu.title
        contentWidth: availableWidth
        ColumnLayout {
            width: parent.width
            spacing: theme.tokens.space.none
            ColumnLayout {
                Layout.fillWidth: true
                visible: !menu.alternatePage
                spacing: theme.tokens.space.md
                Label { text: "Desktops"; font.pixelSize: theme.tokens.font.heading; font.bold: true }
                Label { text: "Super + ← / → to switch\nSuper + Shift + ← / → to move a window"; font.pixelSize: theme.tokens.font.caption }
                DesktopAction {
                    id: newDesktop
                    text: "New Desktop"; operation: "create"
                    enabled: menu.currentOpening && !menu.pendingAction.length && (menu.bridge.workspaces.entries || []).length < (menu.bridge.workspaces.limit || 16)
                }
                Repeater {
                    id: desktopRows
                    model: menu.bridge.workspaceEntries
                    ColumnLayout {
                        required property var workspaceInfo
                        required property string workspaceTarget
                        Layout.fillWidth: true
                        spacing: theme.tokens.space.xxs
                        function focusEntry() { switchEntry.forceActiveFocus() }
                        DesktopAction {
                            id: switchEntry
                            text: (workspaceInfo.active ? "✓  " : "") + workspaceInfo.name
                            operation: "switch"; destination: workspaceTarget
                            Accessible.name: "Switch to " + workspaceInfo.name
                        }
                        DesktopAction {
                            text: "Send window here"; operation: "move"; destination: workspaceTarget
                            windowTarget: menu.bridge.workspaces.last_window || ""
                            enabled: menu.currentOpening && !menu.pendingAction.length && windowTarget.length > 0 && !workspaceInfo.active
                            Accessible.name: "Send current window to " + workspaceInfo.name
                        }
                    }
                }
                DesktopAction {
                    text: "Close current Desktop"; operation: "close"
                    destination: menu.bridge.workspaces.active || ""
                    enabled: menu.currentOpening && !menu.pendingAction.length && (menu.bridge.workspaces.entries || []).length > 1
                }
                Label { Layout.fillWidth: true; wrapMode: Text.WordWrap; text: menu.actionError; color: theme.tokens.colors.error; Accessible.role: Accessible.AlertMessage }
            }
            Loader {
                id: alternateLoader
                Layout.fillWidth: true
                visible: menu.alternatePage
                sourceComponent: menu.alternateContent
            }
        }
    }
}
