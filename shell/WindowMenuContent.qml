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
    columnSpacing: 4
    rowSpacing: 2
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
    Label {
        Layout.columnSpan: 4
        id: unavailable
        Layout.fillWidth: true
        font.bold: true
        elide: Text.ElideRight
        leftPadding: 8
        textFormat: Text.PlainText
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
        Layout.columnSpan: 4
        Layout.fillWidth: true
        elide: Text.ElideRight
        leftPadding: 8
        textFormat: Text.PlainText
        color: theme.tokens.colors.muted
        font.pixelSize: theme.tokens.font.small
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
            readonly property bool diagram: arranging || operation.startsWith("tile_")
            Layout.columnSpan: diagram ? 1 : 4
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            Layout.preferredHeight: diagram ? 36 : 26
            Layout.topMargin: operation === "tile_left" || arranging ? 3 : 0
            visible: !content.targetInfo.available ? false : operation === "move_to_other_display"
                     ? content.targetInfo.available && !!content.targetInfo.window.can_move_to_other_display
                     : arranging ? !!content.targetInfo.companion
                     : !(operation.startsWith("tile_") || operation === "untile")
                       || (content.targetInfo.available && !!content.targetInfo.window.can_tile)
            text: modelData.label
            ToolTip.visible: diagram && hovered && !content.menu.pointerGestureActive
            ToolTip.delay: 500
            ToolTip.text: text
            readonly property color ink: !enabled ? colors.disabled : down ? colors.onAccent : colors.text
            background: Rectangle {
                radius: 6
                color: action.down ? action.colors.accentPressed : action.hovered && action.enabled
                    ? action.colors.selection : action.diagram ? action.colors.surface : "transparent"
                border.width: action.diagram && theme.highContrast ? 1 : 0
                border.color: action.colors.border
            }
            contentItem: Item {
                Label {
                    anchors.fill: parent
                    visible: !action.diagram
                    leftPadding: 4
                    text: action.text
                    color: action.ink
                    verticalAlignment: Text.AlignVCenter
                    elide: Text.ElideRight
                    Accessible.ignored: true
                }
                Rectangle {
                    id: diagramFrame
                    visible: action.diagram
                    anchors.centerIn: parent
                    width: 34
                    height: 24
                    radius: 4
                    color: "transparent"
                    border.color: action.ink
                    readonly property var parts: action.operation.split("_").slice(1)
                    Repeater {
                        model: action.arranging ? 2 : action.diagram ? 1 : 0
                        delegate: Rectangle {
                            required property int index
                            readonly property var sides: action.arranging
                                ? [diagramFrame.parts[index]] : diagramFrame.parts
                            x: sides.includes("right") ? 18 : 3
                            y: sides.includes("bottom") ? 13 : 3
                            width: sides.includes("left") || sides.includes("right") ? 13 : 28
                            height: sides.includes("top") || sides.includes("bottom") ? 8 : 18
                            radius: 2
                            color: index === 1 ? "transparent" : action.enabled && !action.down
                                ? action.colors.accent : action.ink
                            border.width: index === 1 ? 1 : 0
                            border.color: action.ink
                            Accessible.ignored: true
                        }
                    }
                }
            }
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
            onHoveredChanged: {
                if (hovered && content.menu.pointerGestureActive) forceActiveFocus(Qt.MouseFocusReason)
                if (content.menu.visible) content.menu.diagnosticsChanged()
            }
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
        Layout.columnSpan: 4
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        visible: text.length > 0
        text: content.menu.actionError
        color: theme.tokens.colors.error
        Accessible.role: Accessible.AlertMessage
    }
}
