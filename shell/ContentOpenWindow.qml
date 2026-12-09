import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

Window {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    required property var bridge
    required property var controller
    title: controller.desktopItem ? "Luma Desktop Open With"
        : controller.searchResult ? "Luma Search Open With" : "Luma Open With"
    visible: controller.opened
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint
    width: Math.min(600, Math.max(1, bridge.outputWidth - 32))
    height: Math.min(heightLimit, controller.revealingItem ? 252 : Math.ceil(form.implicitHeight + 2 * form.anchors.margins))
    readonly property int heightLimit: Math.max(1, bridge.outputHeight - 64)
    readonly property bool compactLayout: width < 360
    readonly property bool shortLayout: !controller.revealingItem && heightLimit < 280
    readonly property bool veryShortLayout: shortLayout && heightLimit < 200
    readonly property bool emptyChoice: !controller.revealingItem && !controller.busy && !controller.handlers.length
    readonly property size outputSize: Qt.size(bridge.outputWidth, bridge.outputHeight)
    readonly property real outputScale: bridge.panelDisplays[0]?.scale ?? 1
    color: theme.tokens.colors.panel
    property bool initialRevealFocusPending: false
    function focusInitialReveal() {
        if (!visible || !active || !initialRevealFocusPending || !openButton.enabled) return
        initialRevealFocusPending = false
        if (itemPath.activeFocus) openButton.forceActiveFocus(Qt.OtherFocusReason)
    }
    function focusEmptyChoice() {
        if (visible && active && emptyChoice && applications.activeFocus)
            cancelButton.forceActiveFocus(Qt.OtherFocusReason)
    }
    function actionBounds(button) {
        return Qt.rect(x + form.x + actions.x + button.x, y + form.y + actions.y + button.y,
                       button.width, button.height)
    }
    function cancelPointerActions() {
        defaultButton?.cancelPointer()
        openButton?.cancelPointer()
    }
    onOutputSizeChanged: cancelPointerActions()
    onOutputScaleChanged: cancelPointerActions()
    Component.onCompleted: controller.bindWindow(root)
    onVisibleChanged: {
        initialRevealFocusPending = visible && controller.revealingItem
        if (initialRevealFocusPending)
            itemPath.forceActiveFocus(Qt.OtherFocusReason)
        else if (visible)
            applications.forceActiveFocus(Qt.OtherFocusReason)
        focusInitialReveal()
        focusEmptyChoice()
    }
    onActiveChanged: {
        focusInitialReveal()
        focusEmptyChoice()
    }
    onEmptyChoiceChanged: if (emptyChoice) Qt.callLater(focusEmptyChoice)
    onClosing: function(event) { event.accepted = false; controller.cancel(); }
    Shortcut { sequence: "Escape"; onActivated: controller.cancel() }
    Timer {
        interval: 100; repeat: true; running: root.visible
        onTriggered: {
            const p = openButton.mapToItem(root.contentItem, 0, 0)
            const c = cancelButton.mapToItem(root.contentItem, 0, 0)
            const d = defaultButton.mapToItem(root.contentItem, 0, 0)
            const handlers = []
            for (let item of applications.contentItem.children) {
                if (item.objectName && item.objectName.indexOf("content-handler-") === 0) {
                    const point = item.mapToItem(root.contentItem, 0, 0)
                    handlers.push({index: item.index, x: point.x, y: point.y, width: item.width, height: item.height,
                        focused: item.activeFocus,
                        in_view: item.y >= applications.contentY && item.y + item.height <= applications.contentY + applications.height})
                }
            }
            root.controller.recordUi({
                defaults: {x: d.x, y: d.y, width: defaultButton.width, height: defaultButton.height,
                    enabled: defaultButton.enabled, focused: defaultButton.activeFocus, pressed: defaultButton.pressed},
                handlers: handlers, list_focused: applications.activeFocus, request: root.controller.requestKey,
                open: {x: p.x, y: p.y, width: openButton.width, height: openButton.height,
                    enabled: openButton.enabled, focused: openButton.activeFocus},
                cancel: {x: c.x, y: c.y, width: cancelButton.width, height: cancelButton.height,
                    focused: cancelButton.activeFocus},
                visible: root.visible, filesText: root.controller.files
            })
        }
    }
    ColumnLayout {
        id: form
        anchors.fill: parent
        anchors.margins: root.veryShortLayout ? 6 : root.shortLayout ? 8 : root.compactLayout ? 12 : 16
        spacing: root.veryShortLayout ? 2 : root.shortLayout ? 4 : root.compactLayout ? 8 : 10
        Label {
            Layout.fillWidth: true
            text: root.controller.terminalFolder ? qsTr("Open in Terminal")
                : root.controller.revealingItem ? "Show in Files" : root.controller.dockAppName
                ? "Open in " + root.controller.dockAppName : root.controller.folder ? "Open Folder" : "Open With"
            textFormat: Text.PlainText
            elide: Text.ElideRight
            font.pixelSize: root.veryShortLayout ? theme.tokens.font.editor : theme.tokens.font.title
            color: theme.tokens.colors.text
        }
        Label {
            Layout.fillWidth: true
            visible: !root.shortLayout && !root.controller.dockAppName
            text: root.controller.terminalFolder ? qsTr("Open a new Terminal window in this folder.")
                : root.controller.revealingItem ? "Open the containing folder and select this item."
                : root.controller.folder ? "Open the selection in Files." : "Choose an application for these files."
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.text
        }
        ScrollView {
            Layout.fillWidth: true
            Layout.preferredHeight: root.veryShortLayout ? 24 : root.shortLayout ? 36
                : root.compactLayout && !root.controller.revealingItem ? 64 : 84
            clip: true
            TextArea {
                id: itemPath
                text: root.controller.files
                readOnly: true
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.WrapAnywhere
                selectByMouse: true
                Accessible.name: root.controller.revealingItem ? "Selected item" : root.controller.folder ? "Selected folders" : "Selected files"
            }
        }
        ListView {
            id: applications
            visible: !root.controller.revealingItem
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: count ? rowHeight : 0
            Layout.preferredHeight: Math.min(count, 7) * rowHeight
            clip: true
            model: root.controller.handlers
            currentIndex: root.controller.selected
            keyNavigationEnabled: false
            activeFocusOnTab: count > 0
            Accessible.role: Accessible.List
            Accessible.name: "Applications that can open the selection"
            Accessible.description: "Type an application name to select it. Press Enter to focus "
                + openButton.text + ", then press Enter again to confirm."
            property int confirmationKey: 0
            readonly property int rowHeight: Math.max(root.veryShortLayout ? 32 : 36, theme.tokens.font.body + 12)
            Luma.NameJump {
                id: handlerJump
                available: root.visible && root.active && applications.activeFocus && applications.count > 0
                modelGeneration: root.controller.requestKey
                pick: (prefix, includeCurrent) => root.controller.pickNamePrefix(prefix, includeCurrent)
            }
            function revealSelection() {
                const selected = root.controller.selected
                if (!visible || selected < 0 || selected >= count) return
                forceLayout()
                positionViewAtIndex(selected, ListView.Contain)
            }
            function navigate(key) {
                if (!count) return false
                const current = root.controller.selected
                let next
                switch (key) {
                case Qt.Key_Up: next = current - 1; break
                case Qt.Key_Down: next = current + 1; break
                case Qt.Key_Home: next = 0; break
                case Qt.Key_End: next = count - 1; break
                case Qt.Key_PageUp:
                case Qt.Key_PageDown: {
                    const rowHeight = currentItem ? currentItem.height : height
                    const page = Math.max(1, Math.floor(height / Math.max(1, rowHeight)))
                    next = current + (key === Qt.Key_PageUp ? -page : page)
                    break
                }
                default: return false
                }
                next = Math.max(0, Math.min(next, count - 1))
                if (next !== current) root.controller.choose(next)
                return true
            }
            onActiveFocusChanged: if (!activeFocus) confirmationKey = 0
            function handlePress(event) {
                if (!(event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier | Qt.ShiftModifier))
                        && navigate(event.key)) {
                    handlerJump.clear()
                    confirmationKey = 0
                    event.accepted = true
                    return
                }
                if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) {
                    if (handlerJump.handleKey(event)) {
                        confirmationKey = 0
                        event.accepted = true
                    }
                    return
                }
                event.accepted = true
                handlerJump.clear()
                if (!event.isAutoRepeat && openButton.enabled) confirmationKey = event.key
            }
            function handleRelease(event) {
                if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
                event.accepted = true
                if (event.isAutoRepeat) return
                const ready = confirmationKey === event.key && openButton.enabled
                confirmationKey = 0
                if (ready) openButton.forceActiveFocus()
            }
            Keys.onPressed: event => applications.handlePress(event)
            Keys.onReleased: event => applications.handleRelease(event)
            delegate: ItemDelegate {
                required property var modelData
                required property int index
                objectName: "content-handler-" + index
                width: ListView.view.width
                height: applications.rowHeight
                text: modelData.name + (modelData.default && !root.controller.folder ? " (Default)" : "")
                highlighted: root.controller.selected === index
                focus: ListView.isCurrentItem
                activeFocusOnTab: false
                Accessible.role: Accessible.ListItem
                Accessible.name: text
                Accessible.focusable: true
                Accessible.selectable: true
                Accessible.selected: highlighted
                function selectHandler() {
                    if (root.controller.busy) return
                    handlerJump.clear()
                    applications.confirmationKey = 0
                    root.controller.choose(index)
                }
                Accessible.onPressAction: if (enabled) selectHandler()
                onClicked: selectHandler()
                Keys.onPressed: event => applications.handlePress(event)
                Keys.onReleased: event => applications.handleRelease(event)
                id: handlerRow
                contentItem: RowLayout {
                    spacing: theme.tokens.space.sm
                    Luma.PlatformIcon {
                        source: handlerRow.modelData.icon_url
                        Layout.preferredWidth: 24
                        Layout.preferredHeight: 24
                    }
                    Label {
                        Layout.fillWidth: true
                        text: handlerRow.text
                        textFormat: Text.PlainText
                        color: handlerRow.highlighted && !handlerRow.down ? handlerRow.palette.highlightedText : handlerRow.palette.text
                        elide: Text.ElideRight
                        Accessible.ignored: true
                    }
                }
            }
            onCurrentIndexChanged: Qt.callLater(revealSelection)
            onModelChanged: Qt.callLater(revealSelection)
            onHeightChanged: Qt.callLater(revealSelection)
            ScrollBar.vertical: ScrollBar {}
        }
        ScrollView {
            Layout.fillWidth: true
            Layout.preferredHeight: root.veryShortLayout ? 24 : root.shortLayout ? 32 : 40
            contentWidth: availableWidth
            clip: true
            TextArea {
                text: [root.controller.message, root.controller.revealingItem ? ""
                    : root.controller.defaultApplications.message].filter(message => message.length).join("\n")
                readOnly: true
                selectByMouse: true
                activeFocusOnTab: text.length > 0
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.WrapAtWordBoundaryOrAnywhere
                padding: 0
                background: null
                color: theme.tokens.colors.text
                Accessible.name: "Application chooser status"
                AccessibleAnnouncement {
                    anchors.fill: parent
                    bridge: root.bridge
                    sourceVisible: root.visible && root.active && !root.emptyChoice
                    announcement: root.controller.messageIsFailure ? root.controller.message : ""
                    // Let legacy readers process the restored Open button focus before the refusal.
                    legacyDelay: 500
                }
            }
        }
        Label {
            Layout.fillWidth: true
            visible: !root.controller.revealingItem
            text: root.controller.defaultApplications.fileTypes ? "Default for: " + root.controller.defaultApplications.fileTypes : ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            ToolTip.visible: typeHover.hovered
            ToolTip.text: text
            HoverHandler { id: typeHover }
            color: theme.tokens.colors.text
        }
        RowLayout {
            id: actions
            Layout.alignment: Qt.AlignRight
            Button {
                id: defaultButton
                text: "Set as Default"
                visible: !root.controller.revealingItem && !root.controller.dockAppName
                enabled: visible && root.controller.ready && !root.controller.busy
                    && !root.controller.target.default && root.controller.defaultApplications.canSave
                readonly property rect pointerBounds: root.actionBounds(defaultButton)
                readonly property string choice: root.controller.requestKey + ":"
                    + (root.controller.target.desktop_id || "") + ":" + (root.controller.target.entry_fingerprint || "")
                property string pressedChoice: ""
                property int pressedKey: 0
                function arm(key) { pressedChoice = choice; pressedKey = key; }
                function cancel() { pressedChoice = ""; pressedKey = 0; }
                function cancelPointer() { if (!pressedKey) cancel(); }
                function confirm() {
                    const original = pressedChoice
                    cancel()
                    if (enabled && original === choice) root.controller.defaultApplications.save()
                }
                onPressed: arm(0)
                onClicked: confirm()
                onCanceled: cancel()
                onPointerBoundsChanged: cancelPointer()
                onChoiceChanged: cancel()
                onEnabledChanged: if (!enabled) cancel()
                onActiveFocusChanged: if (!activeFocus) cancel()
                Keys.onPressed: function(event) {
                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                        event.accepted = true
                        if (!event.isAutoRepeat) arm(event.key)
                    }
                }
                Keys.onReleased: function(event) {
                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                        event.accepted = true
                        if (!event.isAutoRepeat && pressedKey === event.key) confirm()
                    }
                }
                Accessible.onPressAction: if (enabled) root.controller.defaultApplications.save()
            }
            Button {
                id: cancelButton
                text: "Cancel"
                Accessible.description: root.emptyChoice ? root.controller.message : ""
                onClicked: root.controller.cancel()
            }
            Button {
                id: openButton
                objectName: "content-open-confirm"
                text: root.controller.revealingItem ? "Show in Files" : "Open"
                enabled: root.controller.ready
                property string launchTarget: root.controller.target.desktop_id || ""
                property string launchFingerprint: root.controller.target.entry_fingerprint || ""
                property string launchOwnerKey: "content:" + root.controller.requestKey + ":" + launchTarget
                property string launchContentRequest: root.controller.requestKey
                property string activationHandle: ""
                property int activationKey: 0
                readonly property rect pointerBounds: root.actionBounds(openButton)
                function cancel() { if (activationHandle.length) desktop.cancelLaunchAction(activationHandle); activationHandle = ""; activationKey = 0; }
                function cancelPointer() {
                    if (!activationKey && activationHandle.length) cancel()
                }
                function begin() { if (root.controller.busy) return; cancel(); activationHandle = desktop.beginLaunchActivation(null, openButton, launchTarget, desktop.captureInput()); }
                function finish() {
                    const original = activationHandle
                    activationHandle = ""; activationKey = 0
                    if (original.length) root.controller.started(desktop.completeLaunchActivation(original, desktop.captureInput()))
                }
                onPressed: if (!activeFocus || !activationHandle.length) begin()
                onReleased: finish()
                onCanceled: cancel()
                onEnabledChanged: {
                    if (!enabled) cancel()
                    else root.focusInitialReveal()
                }
                onLaunchFingerprintChanged: cancel()
                onActiveFocusChanged: if (!activeFocus) cancel()
                onPointerBoundsChanged: cancelPointer()
                Keys.onPressed: function(event) {
                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                        event.accepted = true
                        if (!event.isAutoRepeat) { begin(); activationKey = event.key; }
                    }
                }
                Keys.onReleased: function(event) {
                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                        event.accepted = true
                        if (!event.isAutoRepeat && activationKey === event.key) finish()
                    }
                }
                Accessible.onPressAction: root.controller.started(desktop.launchAccessible(null, openButton, launchTarget))
            }
        }
    }
}
