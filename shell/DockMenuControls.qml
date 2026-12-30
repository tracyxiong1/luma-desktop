import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

// Shared by application and Trash menus. The menu owns pending requests.
// Each control keeps its own press until release, cancellation or teardown.
QtObject {
    required property var bridge
    required property var appearance
    required property bool verticalDock
    signal snapshotRequested()

    component ActionLabel: Label {
        id: actionLabel
        required property bool verticalDock
        required property string symbol
        leftPadding: glyph.active ? 26 : 0
        textFormat: Text.PlainText
        elide: Text.ElideRight
        verticalAlignment: Text.AlignVCenter
        Accessible.ignored: true
        Loader {
            id: glyph
            active: actionLabel.symbol.length > 0
            anchors.verticalCenter: parent.verticalCenter
            width: 18
            height: 18
            sourceComponent: Item {
                SystemMenuSymbol {
                    anchors.centerIn: parent
                    verticalDock: actionLabel.verticalDock
                    action: actionLabel.symbol
                    ink: actionLabel.color
                }
            }
        }
    }

    component LaunchItem: ItemDelegate {
        id: menuLaunch
        required property DockMenuControls controls
        required property var menu
        required property string launchTarget
        required property string launchOwnerKey
        required property string launchFingerprint
        property string launchDesktopAction: ""
        property bool launchBlocked: false
        property string blockedReason: ""
        property string launchError: qsTranslate("Shell", "Could not run this application action.")
        property string launchHandle: ""
        property int launchKey: 0
        enabled: controls.bridge.directory.ready
        hoverEnabled: true
        highlighted: (activeFocus && !menu.awaitingCommand) || down
        Accessible.role: Accessible.MenuItem
        Accessible.name: text
        background: Rectangle {
            implicitHeight: 28
            radius: menuLaunch.controls.appearance.tokens.radius.medium
            color: menuLaunch.highlighted && menuLaunch.enabled ? menuLaunch.controls.appearance.menuSelection.fill : "transparent"
        }
        property string symbol: launchDesktopAction === "new-window" ? "NewWindow"
            : ["NewWindow", "OpenTrash", "ReviewEmptyTrash"].includes(launchDesktopAction)
            ? launchDesktopAction : ""
        contentItem: ActionLabel {
            verticalDock: menuLaunch.controls.verticalDock
            text: menuLaunch.text
            symbol: menuLaunch.symbol
            color: !menuLaunch.enabled ? menuLaunch.controls.appearance.tokens.colors.disabled
                : menuLaunch.highlighted ? menuLaunch.controls.appearance.menuSelection.ink : menuLaunch.controls.appearance.tokens.colors.text
        }
        function cancelActivation() {
            if (launchHandle.length) controls.bridge.cancelLaunchAction(launchHandle)
            launchHandle = ""
            launchKey = 0
        }
        function invalidateActivation() {
            cancelActivation()
            // A literal owner key can precede both the controls binding
            // and the bridge supplied by the enclosing window delegate.
            if (controls?.bridge) controls.bridge.invalidateLaunchItem(menuLaunch)
        }
        function canLaunch() {
            if (menu.pendingLaunch.length || !enabled) return false
            menu.actionError = ""
            if (!launchBlocked) return true
            menu.actionError = blockedReason
            controls.bridge.directory.refresh()
            return false
        }
        function beginActivation(key) {
            if (!canLaunch()) return
            cancelActivation()
            launchKey = key
            launchHandle = controls.bridge.beginLaunchActivation(menu, menuLaunch, launchTarget, controls.bridge.captureInput())
            if (!launchHandle.length) menu.actionError = launchError
        }
        function submitted(action) {
            if (!action.length) {
                menu.actionError = launchError
                return
            }
            menu.pendingLaunchError = launchError
            menu.pendingLaunch = action
        }
        function finishActivation() {
            const original = launchHandle
            launchHandle = ""
            launchKey = 0
            if (original.length) submitted(controls.bridge.completeLaunchActivation(original, controls.bridge.captureInput()))
        }
        onPressed: {
            forceActiveFocus(Qt.MouseFocusReason)
            beginActivation(0)
        }
        onClicked: finishActivation()
        onCanceled: cancelActivation()
        onHoveredChanged: controls.snapshotRequested()
        onActiveFocusChanged: {
            if (!activeFocus) cancelActivation()
            controls.snapshotRequested()
        }
        onLaunchOwnerKeyChanged: invalidateActivation()
        onLaunchFingerprintChanged: invalidateActivation()
        onVisibleChanged: if (!visible) invalidateActivation()
        onEnabledChanged: if (!enabled) invalidateActivation()
        Component.onDestruction: invalidateActivation()
        Accessible.onPressAction: {
            if (!canLaunch()) return
            cancelActivation()
            submitted(controls.bridge.launchAccessible(menu, menuLaunch, launchTarget))
        }
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => {
            if (menu.handleKey(event)) return
            if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                event.accepted = true
                if (!event.isAutoRepeat && !launchHandle.length) beginActivation(event.key)
            }
        }
        Keys.onReleased: event => {
            if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                event.accepted = true
                if (!event.isAutoRepeat && launchKey === event.key) finishActivation()
            }
        }
    }

    component ActionButton: MenuActionButton {
        required property DockMenuControls controls
        appearance: controls.appearance
    }

    component WindowAction: ActionButton {
        id: windowStateButton
        required property var modelData
        required property var menu
        property bool quick: false
        readonly property string operation: modelData.operation
        property string destinationWorkspace: ""
        property string windowTarget: menu.selectedWindowTarget
        property string stateHandle: ""
        property int stateKey: 0
        readonly property bool tiling: operation.startsWith("tile_") || operation === "untile"
        readonly property bool arranging: operation.startsWith("arrange_")
        readonly property bool applicationWindows: operation === "minimize_application"
            || operation === "restore_application"
        readonly property bool workspaceMove: operation === "move_window_here" || operation === "move_application_here"
            || operation === "move_window_to_workspace"
        readonly property var companion: menu.windowInfo.companion
        readonly property var tileState: menu.windowInfo.window
        readonly property string tileRestriction: (menu.windowInfo.tile_restrictions || {})[operation] || ""
        Layout.fillWidth: true
        readonly property bool diagram: arranging || operation.startsWith("tile_")
        rightPadding: !diagram && Layout.columnSpan === 2 ? 3 : windowStateButton.appearance.tokens.space.sm
        // A partially filled window can show both Fill and Restore. Keep
        // the two rows of four layout diagrams aligned below the commands.
        readonly property bool bothFillActions: menu.windowInfo.enabled_operations?.includes("unmaximize")
            && menu.windowInfo.enabled_operations.includes("maximize") || false
        Layout.columnSpan: diagram ? 1 : (operation === "center" && bothFillActions)
            || operation === "move_to_other_display" || operation === "untile"
            || operation === "close" || operation === "application_overview"
            || applicationWindows || workspaceMove ? 4 : 2
        Layout.minimumWidth: 0
        Layout.preferredHeight: diagram ? 30 : 26
        ToolTip.visible: diagram && hovered && !down
        ToolTip.delay: 500
        ToolTip.text: text
        readonly property color ink: !enabled ? colors.disabled : down ? colors.onAccent : colors.text
        background: Rectangle {
            radius: 6
            color: !windowStateButton.enabled ? windowStateButton.colors.panel
                : windowStateButton.down ? windowStateButton.colors.accentPressed
                : windowStateButton.hovered ? windowStateButton.colors.selection
                : windowStateButton.diagram ? windowStateButton.colors.surface : "transparent"
            border.color: windowStateButton.activeFocus ? windowStateButton.colors.focus : windowStateButton.colors.border
            border.width: windowStateButton.activeFocus ? 2 : windowStateButton.appearance.highContrast ? 1 : 0
        }
        contentItem: Item {
            Label {
                id: commandLabel
                anchors.fill: parent
                visible: !windowStateButton.diagram
                text: windowStateButton.text
                textFormat: Text.PlainText
                color: windowStateButton.ink
                verticalAlignment: Text.AlignVCenter
                elide: Text.ElideRight
                Accessible.ignored: true
                readonly property int iconSpace: 20
                leftPadding: symbolLoader.active ? iconSpace : 0
                TextMetrics {
                    id: commandMetrics
                    text: commandLabel.text
                    font: commandLabel.font
                }
                Loader {
                    id: symbolLoader
                    // Never elide an otherwise readable command to fit its icon.
                    active: commandLabel.visible && Math.ceil(commandMetrics.advanceWidth) + commandLabel.iconSpace <= commandLabel.width
                    anchors.verticalCenter: parent.verticalCenter
                    x: (16 - width) / 2
                    sourceComponent: windowStateButton.quick ? fileSymbol : windowSymbol
                    Component {
                        id: windowSymbol
                        PanelSymbol {
                            glyph: windowStateButton.operation
                            ink: windowStateButton.ink
                        }
                    }
                    Component {
                        id: fileSymbol
                        SystemMenuSymbol {
                            action: windowStateButton.operation === "new_files_window" ? "NewWindow" : "OpenTrash"
                            ink: windowStateButton.ink
                        }
                    }
                }
            }
            WindowLayoutDiagram {
                anchors.centerIn: parent
                visible: windowStateButton.diagram
                layoutKey: windowStateButton.operation
                ink: windowStateButton.ink
                fill: windowStateButton.enabled && !windowStateButton.down
                    ? windowStateButton.colors.accent : windowStateButton.ink
            }
        }
        text: qsTranslate("WindowMenuContent", modelData.label)
        focusPolicy: Qt.StrongFocus
        visible: !menu.windowInfo.available || menu.windowInfo.hidden_commands?.includes(operation)
            ? false : operation === "move_to_other_display"
            ? !!(tileState && tileState.can_move_to_other_display)
            : operation === "application_overview" || applicationWindows || workspaceMove || quick
            ? !!tileState && menu.windowInfo.enabled_operations.includes(operation)
            : arranging ? !!companion
            : !tiling || !!(tileState && tileState.can_tile)
        enabled: visible && menu.windowInfo.available
            && menu.windowInfo.enabled_operations.includes(operation)
        Accessible.name: text
        Accessible.description: arranging
            ? (menu.windowInfo.arrangement_restrictions || {})[operation]
              || qsTranslate("Shell", "Arrange with %1").arg(companion?.title || qsTranslate("Shell", "Untitled window"))
            : operation === "application_overview" ? qsTranslate("Shell", "Open the selected application's window overview")
            : operation === "minimize_application" ? qsTranslate("Shell", "Minimize every window in this application instance")
            : operation === "restore_application" ? qsTranslate("Shell", "Restore this application's minimized windows on their original desktops")
            : operation === "move_window_here" ? qsTranslate("Shell", "Move the selected window to the current desktop")
            : operation === "move_application_here" ? qsTranslate("Shell", "Move this application's windows to the current desktop")
            : operation === "new_files_window" ? qsTranslate("Shell", "Open a new Files window in Home")
            : operation === "open_files_trash" ? qsTranslate("Shell", "Open Trash in a new Files window")
            : tileRestriction || qsTr("Apply to the selected window")
        function cancelState() {
            if (stateHandle.length) controls.bridge.cancelWindowActivation(stateHandle)
            stateHandle = ""
            stateKey = 0
        }
        function beginState(key) {
            if (menu.pendingAction.length) return
            cancelState()
            stateKey = key
            stateHandle = controls.bridge.beginWindowState(menu, windowStateButton,
                windowTarget, operation, controls.bridge.captureInput())
            menu.actionError = stateHandle.length ? "" : "Could not start this window action."
        }
        function finishState() {
            const receipt = controls.bridge.captureInput()
            if (!stateHandle.length || !receipt.length) { cancelState(); return }
            const original = stateHandle
            stateHandle = ""
            stateKey = 0
            menu.pendingAction = controls.bridge.completeWindowState(menu,
                windowStateButton, windowTarget, operation, original, receipt)
            menu.actionError = menu.pendingAction.length ? "" : "Could not complete this window action."
        }
        onPressed: beginState(0)
        onClicked: finishState()
        onCanceled: cancelState()
        onHoveredChanged: controls.snapshotRequested()
        onActiveFocusChanged: {
            if (!activeFocus) cancelState()
            controls.snapshotRequested()
        }
        onVisibleChanged: if (!visible) cancelState()
        onEnabledChanged: if (!enabled) cancelState()
        onWindowTargetChanged: cancelState()
        onOperationChanged: cancelState()
        onDestinationWorkspaceChanged: cancelState()
        Component.onDestruction: cancelState()
        Accessible.onPressAction: {
            if (!enabled || !visible) return
            cancelState()
            if (!menu.pendingAction.length)
                menu.pendingAction = controls.bridge.stateWindowAccessible(menu,
                    windowStateButton, windowTarget, operation)
        }
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => {
            if (event.key === Qt.Key_Left && menu.page === "window") {
                event.accepted = menu.handleKey(event)
            } else if (event.key === Qt.Key_Left || event.key === Qt.Key_Up) {
                event.accepted = true
                menu.moveStateFocus(windowStateButton, -1)
            } else if (event.key === Qt.Key_Right || event.key === Qt.Key_Down) {
                event.accepted = true
                menu.moveStateFocus(windowStateButton, 1)
            } else if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                event.accepted = true
                if (!event.isAutoRepeat && !stateHandle.length) beginState(event.key)
            } else event.accepted = menu.handleKey(event)
        }
        Keys.onReleased: event => {
            if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                event.accepted = true
                if (!event.isAutoRepeat && stateKey === event.key) finishState()
            }
        }
    }

    component Preference: ActionButton {
        id: preference
        required property var menu
        readonly property bool selected: enabled && ((activeFocus && !menu.awaitingCommand) || down)
        background: Rectangle {
            implicitHeight: 28
            radius: preference.appearance.tokens.radius.medium
            color: preference.selected ? preference.appearance.menuSelection.fill : "transparent"
        }
        required property string symbol
        property string destination: ""
        contentItem: ActionLabel {
            verticalDock: preference.controls.verticalDock
            text: preference.text
            symbol: preference.symbol
            color: preference.selected ? preference.appearance.menuSelection.ink : preference.colors.text
            rightPadding: preference.destination && preference.destination !== "main" ? 20 : 0
            leftPadding: preference.destination === "main" || preference.symbol ? 26 : 0
            Luma.SubmenuChevron {
                visible: preference.destination.length > 0
                x: preference.destination === "main" ? 4 : parent.width - width - 4
                rotation: preference.destination === "main" ? 180 : 0
                anchors.verticalCenter: parent.verticalCenter
                ink: parent.color
            }
        }
        property var submit: null
        property var confirmation: null
        down: pressed || confirmation !== null
        Accessible.name: text
        function confirmationKey(key) {
            return key === Qt.Key_Space || key === Qt.Key_Return || key === Qt.Key_Enter
        }
        function cancelConfirmation() {
            confirmation = null
        }
        function applyPreference(keyboard) {
            cancelConfirmation()
            if (!visible || !enabled) return
            if (destination) {
                menu.changePage(destination)
                return
            }
            if (!submit) return
            const error = submit(keyboard)
            if (error.length) menu.actionError = error
            else menu.close()
        }
        onClicked: applyPreference(false)
        Accessible.onPressAction: applyPreference(false)
        onActiveFocusChanged: {
            if (!activeFocus) cancelConfirmation()
            controls.snapshotRequested()
        }
        onDownChanged: controls.snapshotRequested()
        onVisibleChanged: if (!visible) cancelConfirmation()
        onEnabledChanged: if (!enabled) cancelConfirmation()
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => {
            if (event.key === Qt.Key_Right && destination && destination !== "main") {
                event.accepted = true
                if (!event.isAutoRepeat) menu.changePage(destination)
            } else if (confirmationKey(event.key)) {
                menu.awaitingCommand = false
                event.accepted = true
                if (!event.isAutoRepeat && menu.openingKey.length
                        && confirmation?.opening !== menu.openingKey && controls.bridge.captureInput().length)
                    confirmation = {opening: menu.openingKey, key: event.key}
            } else event.accepted = menu.handleKey(event)
        }
        Keys.onReleased: event => {
            event.accepted = confirmationKey(event.key)
            if (!event.accepted || event.isAutoRepeat || confirmation?.key !== event.key) return
            const opening = confirmation.opening
            cancelConfirmation()
            // Core can retire the held key before QML receives the resize.
            if (opening === menu.openingKey && controls.bridge.captureInput().length) applyPreference(true)
        }
    }
}
