import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ColumnLayout {
    id: content
    required property var bridge
    required property var menu
    required property string windowTarget
    property var targetInfo: ({available: false})
    spacing: theme.tokens.space.md
    function refresh() { targetInfo = bridge.menuWindowInfo(windowTarget) }
    function focusEntry() {
        const first = actions.itemAt(0)
        if (first && first.enabled) first.forceActiveFocus(Qt.TabFocusReason)
        else if (!targetInfo.available) unavailable.forceActiveFocus(Qt.TabFocusReason)
    }
    onWindowTargetChanged: refresh()
    onTargetInfoChanged: {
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
            content.menu.actionError = accepted ? "" : (reason || "Window action did not finish.")
        }
    }
    Label { text: "Window"; font.pixelSize: theme.tokens.font.heading; font.bold: true }
    Label {
        id: unavailable
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        text: content.targetInfo.available ? content.targetInfo.window.title : "No selected window"
        Accessible.name: text
        onActiveFocusChanged: {
            if (activeFocus) { content.menu.pageFocusPending = false; content.menu.focusedItem = unavailable }
            else if (content.menu.focusedItem === unavailable) content.menu.focusedItem = null
        }
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => { if (!content.menu.handleMenuKey(event)) event.accepted = false }
    }
    Label {
        Layout.fillWidth: true
        elide: Text.ElideRight
        readonly property var companion: content.targetInfo.companion
        visible: !!companion
        text: companion ? qsTr("Arrange with %1").arg(companion.title || qsTr("Untitled window")) : ""
    }
    Repeater {
        id: actions
        model: [{operation: "activate", label: "Activate Window"},
                {operation: "minimize", label: "Minimize"},
                {operation: "maximize", label: "Fill"},
                {operation: "unmaximize", label: "Restore from Fill"},
                {operation: "fullscreen", label: "Full Screen"},
                {operation: "unfullscreen", label: "Exit Full Screen"},
                {operation: "center", label: qsTr("Center Window")},
                {operation: "move_to_other_display", label: "Move to Other Display"}]
                .concat(Array.from(content.bridge.tileMenuActions), [{operation: "close", label: qsTr("Close Window")}])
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
            Layout.fillWidth: true
            visible: operation === "move_to_other_display"
                     ? content.targetInfo.available && !!content.targetInfo.window.can_move_to_other_display
                     : arranging ? !!content.targetInfo.companion
                     : !(operation.startsWith("tile_") || operation === "untile")
                       || (content.targetInfo.available && !!content.targetInfo.window.can_tile)
            text: modelData.label
            Rectangle {
                anchors.fill: parent
                anchors.margins: 1
                radius: theme.tokens.radius.small
                color: theme.tokens.colors.transparent
                border.width: 2
                border.color: theme.tokens.colors.focus
                visible: action.activeFocus
            }
            Accessible.name: text
            Accessible.description: arranging ? (content.targetInfo.arrangement_restrictions || {})[operation]
                || qsTr("Arrange with %1").arg(content.targetInfo.companion?.title || qsTr("Untitled window"))
                : tileRestriction
                || (operation === "activate" ? content.targetInfo.tile_size_summary : "")
                || "Apply to the window selected when this menu opened"
            enabled: content.targetInfo.available && content.targetInfo.enabled_operations.includes(operation)
                     && content.menu.visible
                     && content.menu.alternatePage && !content.menu.pendingAction.length
            function cancel() {
                if (handle.length) content.bridge.cancelWindowActivation(handle)
                handle = ""
                confirmKey = 0
            }
            hoverEnabled: true
            onHoveredChanged: if (hovered && content.menu.pointerGestureActive) forceActiveFocus(Qt.MouseFocusReason)
            function pointerRelease(receipt) {
                cancel()
                content.menu.pendingAction = content.bridge.releasePointerWindow(content.menu,
                    action, windowTarget, operation, receipt)
                if (!content.menu.pendingAction.length) content.menu.actionError = "Pointer selection is unavailable."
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
                if (!content.menu.pendingAction.length) content.menu.actionError = "Window changed. Please choose again."
            }
            onPressed: begin()
            onClicked: complete()
            Accessible.onPressAction: {
                cancel()
                if (!enabled || !visible) return
                content.menu.pendingAction = content.bridge.stateWindowAccessible(content.menu,
                    action, windowTarget, operation)
                if (!content.menu.pendingAction.length) content.menu.actionError = "Window action is unavailable."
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
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        text: content.menu.actionError
        color: theme.tokens.colors.error
        Accessible.role: Accessible.AlertMessage
    }
}
