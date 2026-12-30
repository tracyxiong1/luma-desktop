import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

Popup {
    id: menu
    required property var bridge
    property bool explicitPosition: false
    property point parentPosition: Qt.point(0, 0)
    property bool workspacePage: true
    property size dockMenuSize: Qt.size(0, 0)
    readonly property bool dockMenu: dockMenuSize.width > 0
    readonly property bool trackNativePointer: dockMenu
    readonly property bool trackNativeEnter: dockMenu || (navigationEnabled && !workspacePage)
    Connections {
        target: menu.bridge
        enabled: menu.dockMenu && menu.opened
        function onPopupPointerMoved(popup, x, y, held) {
            if (popup === menu && !held && !menu.focusedItem?.confirmKey) menu.movePointerAt(x, y, held)
        }
    }
    popupType: Popup.Window
    palette: Luma.ControlPalette { appearance: theme }
    property var pointerHeaders: []
    property int pressedHeaderIndex: -1
    property bool closeOnHeaderRelease: false
    property bool pointerGestureActive: false
    property var lastPointerRelease: ({})
    onPointerGestureActiveChanged: {
        if (!pointerGestureActive && visible && !focusedItem) focusEntry()
        diagnosticsChanged()
    }
    function openPointer(press) {
        if (!bridge.beginPopupInput(menu, 6, press, "")) return false
        closeOnHeaderRelease = false
        pressedHeaderIndex = -1
        pointerGestureActive = true
        open()
        return true
    }
    function releasePointerAt(x, y, receipt) {
        if (!pointerGestureActive) return
        pointerGestureActive = false
        lastPointerRelease = {x: x, y: y, receipt: receipt, action: ""}
        const target = receipt.length ? pointerItemAt(x, y) : null
        if (target) {
            lastPointerRelease = {x: x, y: y, receipt: receipt,
                action: target.operation, window: target.windowTarget || ""}
            target.pointerRelease(receipt)
        } else {
            let overHeader = false
            for (let index = 0; index < pointerHeaders.length; ++index) {
                const header = pointerHeaders[index]
                const at = header.mapFromGlobal(x, y)
                if (at.x >= 0 && at.y >= 0 && at.x < header.width && at.y < header.height) {
                    overHeader = true
                    if (closeOnHeaderRelease && index === pressedHeaderIndex) close()
                    break
                }
            }
            if (!overHeader) close()
        }
        closeOnHeaderRelease = false
        diagnosticsChanged()
    }
    function pointerItemAt(x, y) {
        const inside = menuScroll.mapFromGlobal(x, y)
        if (inside.x < 0 || inside.y < 0
                || inside.x >= menuScroll.width || inside.y >= menuScroll.height) {
            return null
        }
        function visit(item) {
            if (item.operation !== undefined && item.visible && item.enabled
                    && typeof item.pointerRelease === "function") {
                const at = item.mapFromGlobal(x, y)
                if (at.x >= 0 && at.y >= 0 && at.x < item.width && at.y < item.height) return item
            }
            for (const child of item.children) {
                const found = visit(child)
                if (found) return found
            }
            return null
        }
        return visit(menu.contentItem)
    }
    function movePointerAt(x, y, held) {
        if (!visible || pendingAction.length) return
        const target = pointerItemAt(x, y)
        if (target) target.forceActiveFocus(Qt.MouseFocusReason)
    }
    property bool navigationEnabled: false
    property bool alternatePage: false
    property Component alternateContent: null
    readonly property bool alternateInstantiated: !!alternateLoader.item
    readonly property int windowCommandCount: alternateLoader.item?.commandCount ?? 0
    readonly property real desktopHeight: desktopsPage.implicitHeight + topPadding + bottomPadding
    readonly property real alternateHeight: (alternateLoader.item?.implicitHeight ?? 0) + topPadding + bottomPadding
    property string alternateTitle: qsTr("Window")
    property string title: alternatePage ? alternateTitle : qsTr("Desktops")
    signal navigate(int direction)
    function cancelFocusedConfirmation() {
        if (focusedItem?.confirmKey) focusedItem.cancel()
    }
    function isConfirmKey(key) {
        return key === Qt.Key_Return || key === Qt.Key_Enter || key === Qt.Key_Space
    }
    MenuNameJump {
        id: actionJump
        available: menu.visible && menu.workspacePage && !menu.editingName && !menu.pendingAction.length
        modelGeneration: menu.alternatePage
        choices: () => menu.availableActions()
        current: menu.focusedItem
        label: action => action.text
        onMatched: action => action.forceActiveFocus(Qt.TabFocusReason)
    }
    function handleMenuKey(event) {
        if (actionJump.handleTyping(event)) {
            event.accepted = true
            pointerGestureActive = false
            cancelFocusedConfirmation()
            return true
        }
        if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return false
        const key = event.key
        const pageKey = navigationEnabled && (key === Qt.Key_Left || key === Qt.Key_Right)
        const actionKey = key === Qt.Key_Up || key === Qt.Key_Down || key === Qt.Key_Home || key === Qt.Key_End
            || key === Qt.Key_PageUp || key === Qt.Key_PageDown
        if (!pageKey && !actionKey) return false
        event.accepted = true
        pointerGestureActive = false
        if (!pendingAction.length) {
            // Navigation also cancels a confirmation at a boundary where focus stays put.
            cancelFocusedConfirmation()
            if (pageKey) navigate(key === Qt.Key_Left ? -1 : 1)
            else moveActionFocus(key)
        }
        return true
    }
    function availableActions() {
        const actions = []
        function addActions(item) {
            if (!item || !item.visible || !item.enabled) return
            if (item.operation !== undefined) {
                actions.push(item)
                return
            }
            for (const child of item.children) addActions(child)
        }
        addActions(alternatePage ? alternateLoader.item : desktopsPage)
        return actions
    }
    function moveActionFocus(key) {
        const actions = availableActions()
        if (!actions.length) return
        const previous = key === Qt.Key_Up || key === Qt.Key_End || key === Qt.Key_PageUp
        let index = actions.indexOf(focusedItem)
        if (key === Qt.Key_Home) index = 0
        else if (key === Qt.Key_End) index = actions.length - 1
        else if (index < 0) index = previous ? actions.length - 1 : 0
        else if (key === Qt.Key_PageUp || key === Qt.Key_PageDown) index = pageIndex(actions, index, previous ? -1 : 1)
        else index = (index + (previous ? -1 : 1) + actions.length) % actions.length
        actions[index].forceActiveFocus(previous ? Qt.BacktabFocusReason : Qt.TabFocusReason)
    }
    function pageIndex(actions, index, direction) {
        const flick = menuScroll.contentItem
        const current = actions[index]
        const origin = current.mapToItem(flick.contentItem, 0, 0).y
        // Include both endpoint rows. A tile is taller than a command, so
        // using the starting height for both directions makes paging drift.
        let target = index
        for (let i = index + direction; i >= 0 && i < actions.length; i += direction) {
            const y = actions[i].mapToItem(flick.contentItem, 0, 0).y
            const span = direction < 0 ? origin + current.height - y : y + actions[i].height - origin
            if (target !== index && span > flick.height) break
            target = i
        }
        return target
    }
    function focusEntry() {
        if (!visible || !workspacePage || pendingAction.length) return
        if (alternatePage) {
            if (alternateLoader.item) alternateLoader.item.focusEntry()
        } else if (newDesktop.enabled) newDesktop.forceActiveFocus()
        else if (desktopRows.itemAt(0)) desktopRows.itemAt(0).focusEntry()
    }
    property int pageFocusGeneration: 0
    property bool pageFocusPending: false
    function preparePageFocus() {
        const generation = ++pageFocusGeneration
        pageFocusPending = visible && !pointerGestureActive
        if (!pageFocusPending) return
        Qt.callLater(function() {
            if (generation === menu.pageFocusGeneration && menu.pageFocusPending
                    && menu.visible && !menu.pointerGestureActive) menu.focusEntry()
        })
    }
    onAlternatePageChanged: {
        Qt.callLater(closeStaleDesktops)
        preparePageFocus()
        diagnosticsChanged()
    }
    width: Math.min(360, Math.max(1, bridge.outputWidth - 2 * theme.tokens.space.xl))
    height: Math.min(480, bridge.outputHeight - 128)
    function fitMenuFrame(targetWidth, targetHeight) {
        bridge.repositionPopup(menu, targetWidth, targetHeight)
        if (nativeMenuWindow?.height !== targetHeight) return
        const frame = contentItem.parent
        if (frame && frame === background.parent) {
            if (frame.height !== targetHeight) frame.height = targetHeight
            if (nativeMenuWindow.width === targetWidth && frame.width !== targetWidth)
                frame.width = targetWidth
        }
        if (workspacePage) Qt.callLater(revealFocus)
    }
    function reposition() {
        if (!opened) return
        if (dockMenu) fitMenuFrame(dockMenuSize.width, dockMenuSize.height)
        else bridge.repositionPopup(menu)
    }
    onParentPositionChanged: if (opened) Qt.callLater(reposition)
    onDockMenuSizeChanged: if (opened) Qt.callLater(reposition)
    Connections {
        // A late configure can restore the height of wrapped hints after the
        // output grows. Reconcile against the layout, not the native size.
        target: menu.dockMenu && menu.opened ? menu.nativeMenuWindow : null
        function onWidthChanged() { Qt.callLater(menu.reposition) }
        function onHeightChanged() { Qt.callLater(menu.reposition) }
    }
    readonly property rect layoutGeometry: Qt.rect(parentPosition.x, parentPosition.y, width, height)
    onLayoutGeometryChanged: if (visible) cancelFocusedConfirmation()
    padding: theme.tokens.space.xl
    focus: true
    readonly property var nativeMenuWindow: contentItem?.Window.window
    property Item focusedItem: null
    signal diagnosticsChanged()
    readonly property string focusedAction: focusedItem ? (focusedItem.Accessible.name || focusedItem.text || "") : ""
    readonly property bool focusedVisible: {
        if (!focusedItem || !visible) return false
        const flick = menuScroll.contentItem
        const at = focusedItem.mapToItem(flick.contentItem, 0, 0)
        return at.y >= flick.contentY && at.y + focusedItem.height <= flick.contentY + flick.height
    }
    function workspaceSnapshot(root) {
        if (!visible) return []
        const result = []
        function visit(item) {
            if (item.operation !== undefined && item.visible) {
                const point = item.mapToItem(root, 0, 0)
                const at = item.mapToItem(menuScroll, 0, 0)
                const action = {name: item.Accessible.name || item.text, window: item.windowTarget || "", enabled: item.enabled, hovered: !!item.hovered,
                    visible: at.y >= 0 && at.y + item.height <= menuScroll.availableHeight,
                    geometry: {x: point.x, y: point.y, width: item.width, height: item.height}}
                if (menu.dockMenu) {
                    const local = item.mapToItem(null, 0, 0)
                    action.popup_geometry = {x: local.x, y: local.y, width: item.width, height: item.height}
                }
                if (item.showShortcut) {
                    action.shortcut = item.shortcut
                    action.shortcut_text = item.shortcutText
                }
                if (item.operation === "switch") {
                    action.label_lines = item.contentItem.lineCount
                    action.label_truncated = item.contentItem.truncated
                }
                result.push(action)
            }
            for (const child of item.children) visit(child)
        }
        visit(menuScroll)
        return result
    }
    property string openingRevision: ""
    property string openingOverviewRevision: ""
    property string openingWindow: ""
    property string openingDesktop: ""
    property string renameTarget: ""
    property Item renameOrigin: null
    readonly property bool editingName: renameTarget.length > 0
    readonly property bool currentOpening: visible && openingRevision === bridge.workspaces.revision
    property string pendingAction: ""
    property string actionError: ""
    function closeStaleDesktops() {
        // The Window page has its own target and lifetime.
        if (visible && workspacePage && !alternatePage && openingRevision.length && !currentOpening && !pendingAction.length)
            close()
    }
    onCurrentOpeningChanged: Qt.callLater(closeStaleDesktops)
    onPendingActionChanged: Qt.callLater(closeStaleDesktops)
    readonly property string layoutFailure: qsTr("Desktop changes could not be saved. Retrying…")
    readonly property string nameFailure: qsTr("Desktop names could not be saved. Retrying…")
    readonly property string storageError: {
        const status = (bridge.workspaces.storage || {}).status
        if (status === "unavailable") return qsTr("Saved desktops could not be loaded. Changes are temporary.")
        if (status === "write_failed") return layoutFailure
        const nameStatus = (bridge.workspaces.name_storage || {}).status
        if (nameStatus === "unavailable") return qsTr("Saved desktop names could not be loaded. Names are temporary.")
        if (nameStatus === "write_failed") return nameFailure
        return ""
    }
    onStorageErrorChanged: diagnosticsChanged()
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    Component.onCompleted: bridge.registerPopup(menu)
    function openPair(press, release) {
        if (bridge.beginPopupInput(menu, 0, press, release)) open()
    }
    function openKey() { if (bridge.beginPopupInput(menu, 1, bridge.capturePopupInput(), "")) open() }
    function openAccessible() { if (bridge.beginPopupAccessible(menu)) open() }
    function identifyDockLayout() { if (dockMenu && opened) bridge.identifyDockWorkspaceMenu(menu) }
    function layoutWindowPage() {
        // Popup.Window may accept input before its first render pass. Lay
        // out the column first so the grid gets its final width before focus.
        if (alternatePage && alternateLoader.item) {
            pageColumn.ensurePolished()
            alternateLoader.item.ensurePolished()
        }
    }
    function startWorkspace() {
        layoutWindowPage()
        openingRevision = bridge.workspaces.revision || ""
        openingOverviewRevision = bridge.workspaces.overview_revision || ""
        openingWindow = bridge.menuInfo.window
        openingDesktop = bridge.workspaces.active || ""
        pendingAction = ""; actionError = ""
        if (pointerGestureActive) focusedItem = null
        else focusEntry()
        Qt.callLater(reposition)
        if (dockMenu) Qt.callLater(identifyDockLayout)
    }
    onOpened: {
        storageNotice.keepMessage()
        if (workspacePage) startWorkspace()
    }
    onClosed: {
        storageNotice.reserved = false
        openingRevision = ""
        openingOverviewRevision = ""
        openingWindow = ""
        openingDesktop = ""
        renameTarget = ""
        renameOrigin = null
        renameField.clear()
        pointerGestureActive = false
    }
    function startRename(destination, origin) {
        const entry = (bridge.workspaces.entries || []).find(item => item.id === destination)
        if (!currentOpening || pendingAction.length || editingName || !entry) return
        renameField.text = entry.name
        renameOrigin = origin
        renameTarget = entry.id
        renameField.forceActiveFocus(Qt.TabFocusReason)
        renameField.selectAll()
    }
    function cancelRename() {
        const origin = renameOrigin || renameEntry
        renameTarget = ""
        renameOrigin = null
        origin.forceActiveFocus(Qt.TabFocusReason)
    }
    function revealFocus() {
        if (!visible || !focusedItem) return
        const flick = menuScroll.contentItem
        if (flick.height < focusedItem.height) return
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
    Connections {
        // Both pages can reflow after a key has already focused a command.
        // Watch the row itself, not contentY, so manual scrolling stays free.
        target: menu.focusedItem
        function onYChanged() { Qt.callLater(menu.revealFocus) }
        function onWidthChanged() { Qt.callLater(menu.revealFocus) }
        function onHeightChanged() { Qt.callLater(menu.revealFocus) }
    }
    background: PopupBackdrop { appearance: theme; reflectedEdge: true }
    Connections {
        target: menu.bridge
        function onNativeFocusChanged() {
            if (menu.dockMenu && menu.opened) Qt.callLater(menu.identifyDockLayout)
        }
        function onPointerMenuArmFinished(popup, accepted, reason) {
            if (popup !== menu || accepted) return
            menu.pointerGestureActive = false
            menu.actionError = reason || qsTr("Pointer menu could not start.")
            if (reason === "pointer_menu_released_outside") menu.close()
        }
        function onWorkspaceActionFinished(id, accepted, reason) {
            if (id !== menu.pendingAction) return
            menu.pendingAction = ""
            if (accepted) menu.close()
            else menu.actionError = reason || qsTr("Desktop change did not finish.")
        }
    }
    component GroupSeparator: MenuSeparator {
        Layout.fillWidth: true
        contentItem: Rectangle {
            implicitHeight: 1
            color: theme.tokens.colors.text
            opacity: theme.highContrast ? 1 : 0.2
        }
    }
    component DesktopAction: MenuActionButton {
        id: desktopAction
        appearance: theme
        required property string operation
        property string destination: ""
        property string windowTarget: ""
        property string workspaceName: ""
        property var localAction: null
        property string handle: ""
        property int confirmKey: 0
        Layout.fillWidth: true
        readonly property bool selected: enabled && (down || activeFocus)
        readonly property color ink: !enabled ? theme.tokens.menuInk.disabled : selected ? theme.menuSelection.ink : colors.text
        leftPadding: 32
        property string shortcut: ""
        readonly property alias shortcutText: hint.symbol
        TextMetrics {
            id: fullBinding
            font: hint.font
            text: desktopAction.shortcut
        }
        readonly property bool showShortcut: shortcut.length > 0
            && width >= leftPadding + contentItem.implicitWidth + fullBinding.advanceWidth + 20
        rightPadding: showShortcut ? fullBinding.advanceWidth + 20 : 8
        Accessible.description: shortcut
        MenuShortcutLabel {
            id: hint
            alignKey: true
            functionKeyColumn: true
            visible: desktopAction.showShortcut
            anchors.right: parent.right
            anchors.rightMargin: 8
            anchors.verticalCenter: parent.verticalCenter
            shortcut: desktopAction.shortcut
            color: desktopAction.enabled && !desktopAction.selected ? theme.tokens.menuInk.muted : desktopAction.ink
        }
        contentItem: Label {
            text: desktopAction.text
            textFormat: Text.PlainText
            font: desktopAction.font
            verticalAlignment: Text.AlignVCenter
            wrapMode: desktopAction.wrapLabel ? Text.Wrap : Text.NoWrap
            elide: desktopAction.wrapLabel ? Text.ElideNone : Text.ElideRight
            color: desktopAction.ink
            Accessible.ignored: true
        }
        background: Rectangle {
            implicitHeight: 28
            radius: menu.dockMenu || theme.highContrast ? 6 : theme.tokens.radius.panel - menu.padding
            color: desktopAction.down ? desktopAction.colors.accentPressed
                : desktopAction.selected ? theme.menuSelection.fill : "transparent"
            border.width: desktopAction.activeFocus && theme.highContrast ? 2 : 0
            border.color: desktopAction.colors.focusContrast
        }
        WorkspaceSymbol {
            anchors.left: parent.left
            anchors.leftMargin: (desktopAction.leftPadding - width) / 2
            anchors.verticalCenter: parent.verticalCenter
            glyph: desktopAction.operation
            ink: desktopAction.ink
            currentDesktop: glyph === "switch" && desktopAction.destination === menu.bridge.workspaces.active
        }
        enabled: menu.currentOpening && !menu.pendingAction.length
        function cancel() {
            if (handle.length) menu.bridge.cancelWorkspaceAction(handle)
            handle = ""
            confirmKey = 0
        }
        onHoveredChanged: {
            if (hovered && menu.pointerGestureActive) forceActiveFocus(Qt.MouseFocusReason)
            // Entering the already focused action changes neither keyboard
            // focus nor the parent panel's frame. Refresh the popup snapshot.
            if (menu.visible) menu.diagnosticsChanged()
        }
        function pointerRelease(receipt) {
            cancel()
            if (localAction) { localAction(); return }
            menu.pendingAction = menu.bridge.releasePointerWorkspace(menu, desktopAction,
                operation, destination, windowTarget, receipt, workspaceName)
            if (!menu.pendingAction.length) menu.actionError = qsTr("Pointer selection is unavailable.")
        }
        function begin(key = 0) {
            cancel()
            if (localAction) { confirmKey = key; return }
            menu.identifyDockLayout()
            handle = menu.bridge.beginWorkspaceAction(operation, destination, windowTarget,
                menu.bridge.captureInput(), workspaceName)
            if (handle.length) confirmKey = key
        }
        function complete() {
            const original = handle
            handle = ""
            confirmKey = 0
            if (localAction) { localAction(); return }
            if (!original.length) return
            const receipt = menu.bridge.captureInput()
            if (!receipt.length) {
                menu.bridge.cancelWorkspaceAction(original)
                return
            }
            menu.pendingAction = menu.bridge.completeWorkspaceAction(original, receipt)
            if (!menu.pendingAction.length) menu.actionError = qsTr("Desktop changed. Please choose again.")
        }
        onPressed: begin()
        onClicked: complete()
        Accessible.onPressAction: {
            if (!enabled || !visible || !menu.currentOpening) return
            cancel()
            if (localAction) { localAction(); return }
            menu.pendingAction = menu.bridge.workspaceAccessible(operation, destination, windowTarget, workspaceName)
            if (!menu.pendingAction.length) menu.actionError = qsTr("Desktop change is unavailable.")
        }
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => {
            if (menu.handleMenuKey(event)) return
            if (operation === "switch" && event.key === Qt.Key_F2 && event.modifiers === Qt.NoModifier) {
                event.accepted = true
                if (!event.isAutoRepeat) menu.startRename(destination, desktopAction)
                return
            }
            event.accepted = menu.isConfirmKey(event.key)
            if (event.accepted && enabled && !event.isAutoRepeat && !handle.length) begin(event.key)
        }
        Keys.onReleased: event => {
            event.accepted = menu.isConfirmKey(event.key)
            if (event.accepted && !event.isAutoRepeat && confirmKey === event.key) complete()
        }
        onCanceled: cancel()
        onVisibleChanged: if (!visible) cancel()
        onEnabledChanged: if (!enabled) cancel()
        onActiveFocusChanged: {
            if (activeFocus) { menu.pageFocusPending = false; menu.focusedItem = desktopAction }
            else { if (menu.focusedItem === desktopAction) menu.focusedItem = null; cancel() }
        }
        onOperationChanged: cancel()
        onDestinationChanged: cancel()
        onWindowTargetChanged: cancel()
        onWorkspaceNameChanged: cancel()
        Component.onDestruction: cancel()
    }
    ScrollView {
        id: menuScroll
        anchors.fill: parent
        visible: menu.workspacePage
        Accessible.name: menu.title
        contentWidth: availableWidth
        onAvailableHeightChanged: if (menu.visible) Qt.callLater(menu.revealFocus)
        onContentHeightChanged: if (menu.visible) Qt.callLater(menu.revealFocus)
        ColumnLayout {
            id: pageColumn
            width: parent.width
            spacing: theme.tokens.space.none
            ColumnLayout {
                id: desktopsPage
                Layout.fillWidth: true
                visible: !menu.alternatePage
                onVisibleChanged: if (visible) menu.preparePageFocus()
                spacing: 2
                Label {
                    id: storageNotice
                    // A late write failure or retry must not move a different
                    // action under a stationary pointer. Keep the row until
                    // close, but size wrapped warnings at the current width.
                    readonly property bool saving: menu.bridge.workspaces.storage?.status === "saving"
                        || menu.bridge.workspaces.name_storage?.status === "saving"
                    readonly property bool needed: saving || menu.storageError.length > 0
                    property bool reserved: false
                    function keepMessage() {
                        if (menu.visible && needed) reserved = true
                    }
                    onNeededChanged: keepMessage()
                    component WarningSize: Text {
                        visible: false
                        width: storageNotice.width
                        font: storageNotice.font
                        wrapMode: Text.WordWrap
                        Accessible.ignored: true
                    }
                    WarningSize { id: layoutSize; text: menu.layoutFailure }
                    WarningSize { id: nameSize; text: menu.nameFailure }
                    Layout.fillWidth: true
                    Layout.minimumHeight: Math.max(layoutSize.implicitHeight, nameSize.implicitHeight)
                    visible: needed || reserved
                    wrapMode: Text.WordWrap
                    text: menu.storageError || (saving ? qsTr("Saving…") : qsTr("Changes saved"))
                    color: menu.storageError ? theme.tokens.colors.error : theme.tokens.colors.text
                    Accessible.role: menu.storageError ? Accessible.AlertMessage : Accessible.StaticText
                }
                DesktopAction {
                    id: newDesktop
                    text: qsTr("New Desktop"); operation: "create"
                    enabled: menu.currentOpening && !menu.pendingAction.length && (menu.bridge.workspaces.entries || []).length < (menu.bridge.workspaces.limit || 16)
                }
                DesktopAction {
                    id: renameEntry
                    text: qsTr("Rename Current Desktop…")
                    operation: "edit_desktop_name"
                    visible: !menu.editingName
                    localAction: () => menu.startRename(menu.openingDesktop, renameEntry)
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    visible: menu.editingName
                    TextField {
                        id: renameField
                        Layout.fillWidth: true
                        maximumLength: 128
                        placeholderText: qsTr("Desktop %1").arg(menu.renameTarget)
                        Accessible.name: qsTr("Desktop name")
                        Accessible.description: qsTr("Clear the name to use the default")
                        onActiveFocusChanged: {
                            if (activeFocus) menu.focusedItem = renameField
                            else if (menu.focusedItem === renameField) menu.focusedItem = null
                        }
                        Keys.priority: Keys.BeforeItem
                        Keys.onEscapePressed: event => { event.accepted = true; menu.cancelRename() }
                        Keys.onPressed: event => {
                            if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
                            event.accepted = true
                            if (renameSave.enabled && !event.isAutoRepeat) {
                                renameSave.forceActiveFocus(Qt.TabFocusReason)
                                renameSave.begin(event.key)
                            }
                        }
                    }
                    RowLayout {
                        DesktopAction {
                            id: renameSave
                            text: qsTr("Save Name")
                            operation: "rename"
                            destination: menu.renameTarget
                            workspaceName: renameField.text
                            enabled: menu.currentOpening && menu.editingName && !menu.pendingAction.length
                                && Array.from(renameField.text).length <= 64
                        }
                        DesktopAction {
                            text: qsTr("Cancel")
                            operation: "cancel_desktop_name"
                            localAction: () => menu.cancelRename()
                        }
                    }
                }
                GroupSeparator {}
                DesktopAction {
                    text: menu.bridge.workspaces.desktop_shown ? qsTr("Restore Windows") : qsTr("Show Desktop")
                    shortcut: menu.bridge.shortcutLabels.show_desktop
                    operation: menu.bridge.workspaces.desktop_shown ? "hide_desktop" : "show_desktop"
                }
                DesktopAction {
                    text: qsTr("Window Overview")
                    shortcut: menu.bridge.shortcutLabels.workspace_overview
                    operation: "show_window_overview"
                    enabled: menu.currentOpening && !menu.pendingAction.length
                        && menu.openingOverviewRevision === menu.bridge.workspaces.overview_revision
                }
                DesktopAction {
                    text: qsTr("Application Overview")
                    shortcut: menu.bridge.shortcutLabels.application_overview
                    operation: "show_application_overview"
                    windowTarget: menu.openingWindow
                    enabled: menu.currentOpening && !menu.pendingAction.length && windowTarget.length > 0
                        && menu.openingOverviewRevision === menu.bridge.workspaces.overview_revision
                        && menu.bridge.menuInfo.window === windowTarget
                }
                GroupSeparator {}
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: desktopsPage.width >= 310 ? 32 : 8
                    Layout.rightMargin: 8
                    Layout.topMargin: 3
                    Layout.bottomMargin: 3
                    spacing: 4
                    Repeater {
                        model: [
                            {title: qsTr("Switch desktops"), binding: "Super+Left / Right"},
                            {title: qsTr("Move window"), binding: "Super+Shift+Left / Right"}
                        ]
                        RowLayout {
                            id: directionHint
                            required property var modelData
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                font.pixelSize: theme.tokens.font.small
                                color: theme.tokens.menuInk.muted
                                text: directionHint.modelData.title
                                Accessible.description: directionHint.modelData.binding
                                wrapMode: Text.WordWrap
                            }
                            MenuShortcutLabel {
                                id: directionKeys
                                // Reserve the expanded Linux binding so hover never reflows the menu.
                                Layout.preferredWidth: Math.ceil(bindingWidth.advanceWidth)
                                shortcut: directionHint.modelData.binding
                                font.pixelSize: theme.tokens.font.small
                                color: theme.tokens.menuInk.muted
                                TextMetrics {
                                    id: bindingWidth
                                    font: directionKeys.font
                                    text: directionKeys.shortcut
                                }
                            }
                        }
                    }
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
                            wrapLabel: true
                            // The model's numeric id can lose precision in JavaScript.
                            text: workspaceInfo.custom_name == null ? qsTr("Desktop %1").arg(workspaceTarget) : workspaceInfo.name
                            operation: "switch"; destination: workspaceTarget
                            Accessible.name: qsTr("Switch to %1").arg(switchEntry.text)
                            Accessible.description: qsTr("Press F2 to rename this desktop")
                        }
                        DesktopAction {
                            text: qsTr("Send window here"); operation: "move"; destination: workspaceTarget
                            windowTarget: menu.bridge.workspaces.last_window || ""
                            enabled: menu.currentOpening && !menu.pendingAction.length && windowTarget.length > 0 && !workspaceInfo.active
                            Accessible.name: qsTr("Send current window to %1").arg(switchEntry.text)
                        }
                    }
                }
                GroupSeparator {}
                DesktopAction {
                    text: qsTr("Close current Desktop"); operation: "close"
                    destination: menu.bridge.workspaces.active || ""
                    enabled: menu.currentOpening && !menu.pendingAction.length && (menu.bridge.workspaces.entries || []).length > 1
                }
                Label { Layout.fillWidth: true; visible: text.length > 0; wrapMode: Text.WordWrap; text: menu.actionError; color: theme.tokens.colors.error; Accessible.role: Accessible.AlertMessage }
            }
            Loader {
                id: alternateLoader
                Layout.fillWidth: true
                visible: menu.alternatePage
                onVisibleChanged: if (visible) menu.preparePageFocus()
                sourceComponent: menu.alternateContent
            }
        }
    }
}
