import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

GridLayout {
    columns: 4
    uniformCellWidths: true
    id: content
    required property var bridge
    required property var menu
    required property string windowTarget
    property var targetInfo: ({available: false})
    // The empty page only needs its focusable label. Once a mapped
    // target appears, retain delegates through withdrawal and replies.
    property bool commandsLoaded: false
    readonly property int commandCount: actions.count + arrangements.count
    columnSpacing: 4
    rowSpacing: 2
    // Mirror apply_window_shortcut in the compositor. Corner tiles have no chord.
    readonly property var layoutKeys: ({
        minimize: "Super+M", center: "Ctrl+Super+C", maximize: "Ctrl+Super+F",
        unmaximize: "Ctrl+Super+R", untile: "Ctrl+Super+R",
        tile_left: "Ctrl+Super+Left", tile_right: "Ctrl+Super+Right",
        tile_top: "Ctrl+Super+Up", tile_bottom: "Ctrl+Super+Down",
        arrange_left_right: "Ctrl+Super+Shift+Left", arrange_right_left: "Ctrl+Super+Shift+Right",
        arrange_top_bottom: "Ctrl+Super+Shift+Up", arrange_bottom_top: "Ctrl+Super+Shift+Down"
    })
    function showsCommand(operation) {
        if (!targetInfo.available) return false
        if (targetInfo.hidden_commands.includes(operation)) return false
        if (operation === "move_to_other_display") return !!targetInfo.window.can_move_to_other_display
        if (operation === "untile") return !!targetInfo.window.can_tile
        if (operation.startsWith("arrange_")) return !!targetInfo.companion
        return !operation.startsWith("tile_") || !!targetInfo.window.can_tile
    }
    function refresh() {
        // A state change can hide the focused row before the enabled
        // binding settles. Remember its operation across the model update.
        const operation = menu.focusedItem?.operation
        targetInfo = bridge.menuWindowInfo(windowTarget)
        if (operation && targetInfo.available && menu.visible && menu.alternatePage
                && !menu.pointerGestureActive && !menu.pendingAction.length
                && !targetInfo.enabled_operations.includes(operation))
            menu.preparePageFocus()
    }
    function focusEntry() {
        const first = actions.itemAt(0)
        const entry = targetInfo.available ? first : unavailable
        if (!entry?.enabled) return
        entry.forceActiveFocus(Qt.TabFocusReason)
        // A pointer opening clears the menu selection. Qt may already have
        // restored this same delegate, so activeFocusChanged need not fire.
        if (entry.activeFocus) {
            menu.pageFocusPending = false
            menu.focusedItem = entry
        }
    }
    onWindowTargetChanged: refresh()
    onTargetInfoChanged: {
        if (targetInfo.available) commandsLoaded = true
        if (!targetInfo.available && menu.visible && menu.alternatePage) unavailable.forceActiveFocus(Qt.TabFocusReason)
        else if (menu.visible && menu.alternatePage && !menu.pointerGestureActive
                && !menu.pendingAction.length && (!menu.focusedItem || !menu.focusedItem.enabled)) menu.preparePageFocus()
    }
    Component.onCompleted: refresh()
    Connections { target: content.bridge; function onChanged() { content.refresh() } }
    Connections {
        target: content.bridge
        function onWindowActionFinished(id, accepted, reason) {
            if (id !== content.menu.pendingAction) return
            content.menu.pendingAction = ""
            content.menu.actionError = accepted ? "" : (reason || qsTr("Window action did not finish."))
        }
    }
    Label {
        Layout.columnSpan: 4
        id: unavailable
        Layout.fillWidth: true
        font.weight: content.targetInfo.available ? Font.DemiBold : Font.Normal
        font.pixelSize: content.targetInfo.available ? theme.tokens.font.small : theme.tokens.font.body
        bottomPadding: content.targetInfo.available ? 3 : 0
        color: theme.tokens.menuInk.muted
        PanelSymbol {
            visible: !content.targetInfo.available
            anchors.centerIn: parent
            anchors.horizontalCenterOffset: 15 - parent.width / 2
            glyph: "windows"
            ink: unavailable.color
        }
        elide: Text.ElideRight
        leftPadding: content.targetInfo.available ? 8 : 32
        textFormat: Text.PlainText
        text: content.targetInfo.available ? content.targetInfo.window.title : qsTr("No selected window")
        Accessible.name: text
        onActiveFocusChanged: {
            if (activeFocus) { content.menu.pageFocusPending = false; content.menu.focusedItem = unavailable }
            else if (content.menu.focusedItem === unavailable) content.menu.focusedItem = null
        }
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => { if (!content.menu.handleMenuKey(event)) event.accepted = false }
    }
    Repeater {
        id: actions
        model: !content.commandsLoaded ? null : [{operation: "activate", label: "Activate Window"},
                {operation: "minimize", label: "Minimize"},
                {operation: "maximize", label: "Fill"},
                {operation: "unmaximize", label: "Restore from Fill"},
                {operation: "fullscreen", label: "Full Screen"},
                {operation: "unfullscreen", label: "Exit Full Screen"},
                {operation: "center", label: "Center Window"},
                {operation: "move_to_other_display", label: "Move to Other Display"}]
                .concat(Array.from(content.bridge.tileMenuActions).filter(item => !item.operation.startsWith("arrange_")))
        delegate: commandDelegate
    }
    Label {
        Layout.columnSpan: 4
        Layout.fillWidth: true
        Layout.minimumWidth: 0
        wrapMode: Text.Wrap
        maximumLineCount: 2
        elide: Text.ElideRight
        topPadding: 4
        leftPadding: 8
        rightPadding: 8
        textFormat: Text.PlainText
        color: theme.tokens.menuInk.muted
        font.pixelSize: theme.tokens.font.small
        readonly property var companion: content.targetInfo.companion
        visible: !!companion
        text: companion ? qsTr("Arrange with %1").arg(companion.title || qsTr("Untitled window")) : ""
    }
    Repeater {
        id: arrangements
        model: !content.commandsLoaded ? null : Array.from(content.bridge.tileMenuActions).filter(item => item.operation.startsWith("arrange_"))
            .concat([{operation: "close", label: "Close Window"}])
        delegate: commandDelegate
    }
    Component {
        id: commandDelegate
        MenuActionButton {
            appearance: theme
            id: action
            required property var modelData
            readonly property string operation: modelData.operation
            readonly property bool arranging: operation.startsWith("arrange_")
            readonly property string tileRestriction: (content.targetInfo.tile_restrictions || {})[operation] || ""
            readonly property string windowTarget: content.windowTarget
            property string handle: ""
            property int confirmKey: 0
            readonly property bool diagram: arranging || operation.startsWith("tile_")
            Layout.columnSpan: diagram ? 1 : 4
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            Layout.preferredHeight: diagram ? 36 : theme.highContrast ? 32 : 26
            readonly property bool beginsGroup: operation === "center" || operation === "close"
            Layout.topMargin: beginsGroup ? 9 : diagram ? 3 : 0
            Rectangle {
                visible: action.beginsGroup
                x: 6
                y: -6
                width: Math.max(0, action.width - 12)
                height: 1
                color: action.colors.text
                opacity: theme.highContrast ? 1 : 0.2
                Accessible.ignored: true
            }
            visible: content.showsCommand(operation)
            text: qsTr(modelData.label)
            ToolTip.visible: diagram && hovered && !content.menu.pointerGestureActive
            ToolTip.delay: 500
            readonly property string shortcut: enabled ? content.layoutKeys[operation] || "" : ""
            readonly property alias shortcutText: hint.symbol
            readonly property bool showShortcut: !diagram && !!shortcut
                && contentItem.width >= command.implicitWidth + fullBinding.advanceWidth + 10
            ToolTip.text: shortcut ? text + "   " + shortcut : text
            TextMetrics { id: fullBinding; font: hint.font; text: action.shortcut }
            readonly property bool selected: enabled && (activeFocus || down)
            readonly property color ink: !enabled ? theme.tokens.menuInk.disabled : selected ? theme.menuSelection.ink : colors.text
            background: Rectangle {
                radius: action.diagram ? 6 : 10
                color: action.selected ? theme.menuSelection.fill
                    : action.diagram && theme.highContrast ? action.colors.surface : "transparent"
                // A single recessed strip groups each set of four layouts.
                Rectangle {
                    visible: action.diagram && !theme.highContrast && !action.selected
                    readonly property bool first: ["tile_left", "tile_top_left", "arrange_left_right"].includes(action.operation)
                    readonly property bool last: ["tile_bottom", "tile_bottom_right", "arrange_bottom_top"].includes(action.operation)
                    x: first ? 0 : -content.columnSpacing / 2
                    width: parent.width - x + (last ? 0 : content.columnSpacing / 2)
                    height: parent.height
                    topLeftRadius: first ? 8 : 0
                    bottomLeftRadius: topLeftRadius
                    topRightRadius: last ? 8 : 0
                    bottomRightRadius: topRightRadius
                    color: action.colors.text
                    opacity: theme.scheme === "dark" ? 0.09 : 0.055
                    Accessible.ignored: true
                }
                border.width: action.diagram && theme.highContrast ? 1 : 0
                border.color: action.colors.border
            }
            contentItem: Item {
                PanelSymbol {
                    visible: !action.diagram
                    anchors.verticalCenter: parent.verticalCenter
                    x: 10 - width / 2
                    glyph: action.operation
                    ink: action.ink
                }
                MenuShortcutLabel {
                    id: hint
                    alignKey: true
                    visible: action.showShortcut
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    shortcut: action.shortcut
                    color: action.selected ? action.ink : theme.tokens.menuInk.muted
                }
                Label {
                    id: command
                    anchors.fill: parent
                    anchors.rightMargin: action.showShortcut ? fullBinding.advanceWidth + 10 : 0
                    visible: !action.diagram
                    leftPadding: 26
                    text: action.text
                    color: action.ink
                    verticalAlignment: Text.AlignVCenter
                    elide: Text.ElideRight
                    Accessible.ignored: true
                }
                WindowLayoutDiagram {
                    anchors.centerIn: parent
                    visible: action.diagram
                    layoutKey: action.operation
                    ink: action.ink
                    fill: action.enabled && !action.selected ? action.colors.accent : action.ink
                }
            }
            Rectangle {
                anchors.fill: parent
                anchors.margins: 1
                radius: action.diagram ? 5 : 9
                color: theme.tokens.colors.transparent
                border.width: 2
                border.color: theme.tokens.colors.focusContrast
                visible: action.activeFocus && theme.highContrast
            }
            Accessible.name: text
            Accessible.description: shortcut ? operationDescription + ", " + shortcut : operationDescription
            readonly property string operationDescription: arranging ? (content.targetInfo.arrangement_restrictions || {})[operation]
                || qsTr("Arrange with %1").arg(content.targetInfo.companion?.title || qsTr("Untitled window"))
                : tileRestriction
                || (operation === "activate" ? content.targetInfo.tile_size_summary : "")
                || qsTr("Apply to the window selected when this menu opened")
            enabled: content.targetInfo.available && content.targetInfo.enabled_operations.includes(operation)
                     && content.menu.visible
                     && content.menu.alternatePage && !content.menu.pendingAction.length
            function cancel() {
                if (handle.length) content.bridge.cancelWindowActivation(handle)
                handle = ""
                confirmKey = 0
            }
            // Keyboard focus can arrive before GridLayout has placed the
            // delegates. Publish the actual targets even without pointer motion.
            onWidthChanged: if (content.menu?.visible) content.menu.diagnosticsChanged()
            onYChanged: if (content.menu?.visible) content.menu.diagnosticsChanged()
            hoverEnabled: true
            onHoveredChanged: {
                if (hovered && content.menu.pointerGestureActive) forceActiveFocus(Qt.MouseFocusReason)
                if (content.menu.visible) content.menu.diagnosticsChanged()
            }
            function pointerRelease(receipt) {
                cancel()
                content.menu.pendingAction = content.bridge.releasePointerWindow(content.menu,
                    action, windowTarget, operation, receipt)
                if (!content.menu.pendingAction.length) content.menu.actionError = qsTr("Pointer selection is unavailable.")
            }
            function begin(key = 0) {
                cancel()
                handle = content.bridge.beginWindowState(content.menu, action, windowTarget,
                                                        operation, content.bridge.captureInput())
                if (handle.length) confirmKey = key
            }
            function complete() {
                const receipt = content.bridge.captureInput()
                if (!handle.length || !receipt.length) { cancel(); return }
                const original = handle
                handle = ""
                confirmKey = 0
                content.menu.pendingAction = content.bridge.completeWindowState(content.menu, action, windowTarget,
                                                                               operation, original, receipt)
                if (!content.menu.pendingAction.length) content.menu.actionError = qsTr("Window changed. Please choose again.")
            }
            onPressed: begin()
            onClicked: complete()
            Accessible.onPressAction: {
                cancel()
                if (!enabled || !visible) return
                content.menu.pendingAction = content.bridge.stateWindowAccessible(content.menu,
                    action, windowTarget, operation)
                if (!content.menu.pendingAction.length) content.menu.actionError = qsTr("Window action is unavailable.")
            }
            Keys.priority: Keys.BeforeItem
            Keys.onPressed: event => {
                if (content.menu.handleMenuKey(event)) return
                event.accepted = content.menu.isConfirmKey(event.key)
                if (event.accepted && !event.isAutoRepeat && enabled && !handle.length) begin(event.key)
            }
            Keys.onReleased: event => {
                event.accepted = content.menu.isConfirmKey(event.key)
                if (event.accepted && !event.isAutoRepeat && confirmKey === event.key) complete()
            }
            onCanceled: cancel()
            onVisibleChanged: if (!visible) cancel()
            onEnabledChanged: if (!enabled) cancel()
            onWindowTargetChanged: cancel()
            onActiveFocusChanged: {
                if (activeFocus) { content.menu.pageFocusPending = false; content.menu.focusedItem = action }
                else { if (content.menu.focusedItem === action) content.menu.focusedItem = null; cancel() }
            }
            Component.onDestruction: cancel()
        }
    }
    Label {
        Layout.columnSpan: 4
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        visible: text.length > 0
        text: content.menu.actionError
        color: theme.tokens.colors.error
        Accessible.role: Accessible.AlertMessage
    }
}
