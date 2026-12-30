import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import QtQuick.Shapes as Shapes
import "../ui/Luma" as Luma

Popup {
    id: controls
    required property var bridge
    required property var audio
    required property var bluetooth
    required property var network
    required property var power
    required property var profiles
    required property var notificationController
    required property point parentPosition
    required property int bottomLimit
    readonly property bool explicitPosition: true
    readonly property var sound: audio.view
    readonly property var radio: bluetooth.view
    readonly property var connection: network.view
    readonly property var wifi: network.wifi
    readonly property var wifiNetworks: network.networks.view
    readonly property var supply: power.view
    readonly property var mode: profiles.view
    readonly property Item settingsActionItem: displayButton
    property bool displayRejected: false
    property bool devicesExpanded: false
    property bool clipboardOpen: false
    property bool bluetoothOpen: false
    property bool networksOpen: false
    property bool joinOpen: false
    property bool savedNetworksOpen: false
    property bool discoveryOpen: false
    property bool pairingOpen: false
    property bool pairedOpen: false
    property bool managedOpen: false
    signal clipboardDiagnosticsChanged()
    readonly property var clipboard: bridge.clipboardHistory
    readonly property var discovery: bluetooth.discovery
    readonly property var pairing: bluetooth.pairing
    readonly property var management: bluetooth.management
    readonly property var nativeMenuWindow: contentItem.Window.window
    readonly property Item activePage: powerOpen ? powerPage : clipboardOpen ? clipboardPage
        : managedOpen ? managedPage
        : pairedOpen ? pairedPage
        : pairingOpen ? pairingPage
        : discoveryOpen ? discoveryPage
        : joinOpen ? joinPage
        : savedNetworksOpen ? savedNetworksPage
        : networksOpen ? networksPage
        : bluetoothOpen ? bluetoothPage : controlPage
    property string lockRequest: ""
    property bool lockRejected: false
    popupType: Popup.Window
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    focus: true
    readonly property int fittedWidth: Math.min(360, bridge.outputWidth - 24)
    width: fittedWidth
    readonly property real heightLimit: Math.max(1, bottomLimit - parentPosition.y - theme.tokens.space.sm)
    readonly property real fittedHeight: Math.min(implicitHeight, heightLimit)
    height: fittedHeight
    padding: theme.tokens.space.lg
    Component.onCompleted: bridge.registerPopup(controls)
    onParentPositionChanged: if (opened) Qt.callLater(reposition)

    onFittedWidthChanged: if (opened) Qt.callLater(reposition)
    onFittedHeightChanged: if (opened) Qt.callLater(reposition)
    function fitFrame() {
        // A native resize may complete before the popup frame catches up.
        // Keep the hit area and backdrop aligned with the presented window.
        if (!opened || !nativeMenuWindow) return
        const frame = contentItem.parent
        if (!frame || frame !== background.parent) return
        if (nativeMenuWindow.width === fittedWidth && frame.width !== fittedWidth)
            frame.width = fittedWidth
        if (nativeMenuWindow.height === Math.round(fittedHeight) && frame.height !== fittedHeight)
            frame.height = fittedHeight
    }
    function reposition() {
        if (!opened) return
        bridge.repositionPopup(controls, fittedWidth, Math.round(fittedHeight))
        fitFrame()
    }
    property string panelShortcut: ""
    readonly property bool powerOpen: panelShortcut === "power"
    function openPair(press, release, shortcut = "") {
        if (!bridge.beginPopupInput(controls, 0, press, release)) return
        panelShortcut = shortcut
        open()
    }
    function openKey(shortcut = "") {
        if (!bridge.beginPopupInput(controls, 1, bridge.capturePopupInput(), "")) return
        panelShortcut = shortcut
        open()
    }
    function openAccessible(shortcut = "") {
        if (!bridge.beginPopupAccessible(controls)) return
        panelShortcut = shortcut
        open()
    }
    function revealFocusedControl() {
        if (!opened || !bridge.windowMenuFocused(controls)) return
        const item = nativeMenuWindow?.activeFocusItem
        let ancestor = item
        let inDeviceList = false
        let inAppearance = false
        while (ancestor && ancestor !== activePage) {
            if (ancestor === deviceRows) inDeviceList = true
            if (ancestor === modePicker || ancestor === motionToggle) inAppearance = true
            ancestor = ancestor.parent
        }
        if (!ancestor) return
        if (inDeviceList) revealIn(deviceScroll, item)
        const clipboardList = clipboardPage.list
        if (activePage === clipboardPage && item === clipboardList.currentItem) {
            // Resize can clip the focused delegate inside the list even after
            // the outer page scrolls. Settle the inner list before mapping it.
            clipboardList.positionViewAtIndex(clipboardList.currentIndex, ListView.Contain)
            clipboardList.forceLayout()
        }
        // On short screens show the inline error alongside the focused control.
        if (inAppearance && appearanceError.visible) revealIn(viewport, appearanceError)
        revealIn(viewport, item)
    }
    function revealIn(flick, item) {
        if (!flick.interactive) {
            // The device list gives up its scroll offset when it becomes part
            // of the main page. Settle it before mapping the row into the page.
            if (flick.contentY !== 0) {
                flick.cancelFlick()
                flick.contentY = 0
            }
            return
        }
        const top = item.mapToItem(flick.contentItem, 0, 0).y
        const current = flick.contentY
        // Keep keyboard targets clear of the visual scroll edges, including
        // when a short viewport can barely accommodate the focused control.
        const inset = flick === viewport ? Math.min(viewport.edgeDepth, Math.max(0, (flick.height - item.height) / 2)) : 0
        const position = Math.min(top - inset, Math.max(current, top + item.height + inset - flick.height))
        if (position !== current) {
            flick.cancelFlick()
            flick.contentY = Math.max(0, Math.min(position, flick.contentHeight - flick.height))
        }
    }
    function popupBox(item) {
        if (!opened || !item || !item.visible) return null
        const point = item.mapToItem(contentItem, 0, 0)
        return {x: parentPosition.x + leftPadding + point.x,
            y: parentPosition.y + topPadding + point.y,
            width: item.width, height: item.height}
    }
    function lockGeometry() { return popupBox(lockButton) }
    function clipboardGeometry() {
        return {entry: popupBox(clipboardButton), open: clipboardOpen,
            loaded: clipboardPage.history.loaded, available: clipboardPage.history.available,
            enabled: clipboardPage.history.enabled, count: clipboardPage.history.count,
            images_enabled: clipboardPage.history.images_enabled === true,
            images: popupBox(clipboardPage.imagesBox),
            formatting_enabled: clipboardPage.history.formatting_enabled === true,
            formatting: popupBox(clipboardPage.formattingBox),
            activation_pending: clipboardPage.activationPending,
            matches: clipboardPage.list.count, enable: popupBox(clipboardPage.enableBox),
            clear: popupBox(clipboardPage.clearButton), remove: popupBox(clipboardPage.removeButton),
            search: popupBox(clipboardPage.searchField),
            list_viewport: popupBox(clipboardPage.list), selected: popupBox(clipboardPage.list.currentItem),
            first: popupBox(clipboardPage.list.itemAtIndex(0)), back: popupBox(clipboardPage.backButton)}
    }
    function openClipboard() {
        clipboardOpen = true
        clipboard.watch(true)
        clipboardPage.backButton.forceActiveFocus(Qt.TabFocusReason)
        Qt.callLater(clipboardDiagnosticsChanged)
    }
    function closeClipboard() {
        clipboardOpen = false
        clipboardPage.searchField.text = ""
        clipboard.watch(false)
        Qt.callLater(clipboardDiagnosticsChanged)
    }
    function showNetworks() {
        networksOpen = true
        network.networks.watch(true)
        networksBack.forceActiveFocus(Qt.TabFocusReason)
    }
    function closeNetworks() {
        joinPage.close()
        network.networks.watch(false)
        networksOpen = false
        networksPage.selectedPath = ""
        networksPage.selectedNetwork = ""
    }
    function closeSavedNetworks() {
        savedNetworksPage.clearConfirmation()
        savedNetworksPage.selectedPath = ""
        network.networks.watchSaved(false)
        savedNetworksOpen = false
    }
    onActivePageChanged: {
        if (viewport) viewport.contentY = 0
        Qt.callLater(revealFocusedControl)
    }
    onOpened: {
        Qt.callLater(reposition)
        viewport.contentY = 0
        contentItem.forceActiveFocus()
        audio.watch(true)
        bluetooth.watch(true)
        network.watch(true)
        power.watchPanel(true)
        profiles.watch(true)
        if (panelShortcut === "wifi") showNetworks()
    }
    onClosed: {
        panelShortcut = ""
        closeClipboard()
        closeSavedNetworks()
        closeNetworks()
        pairingOpen = false
        managedOpen = false
        pairedOpen = false
        discoveryOpen = false
        bluetoothOpen = false
        bluetooth.clearPairing()
        bluetooth.clearManagement()
        bluetooth.clearDiscovery()
        devicesExpanded = false
        lockRequest = ""
        lockRejected = false
        displayRejected = false
        appearanceError.visible = false
        audio.watch(false)
        bluetooth.watch(false)
        network.watch(false)
        power.watchPanel(false)
        profiles.watch(false)
    }
    Connections {
        target: controls.nativeMenuWindow
        function onWidthChanged() {
            if (controls.opened && controls.nativeMenuWindow.width !== controls.fittedWidth)
                Qt.callLater(controls.reposition)
            else Qt.callLater(controls.fitFrame)
        }
        function onHeightChanged() { Qt.callLater(controls.fitFrame) }
        function onActiveFocusItemChanged() { Qt.callLater(controls.revealFocusedControl) }
        function onFrameSwapped() {
            if (controls.opened && controls.clipboardOpen) Qt.callLater(controls.clipboardDiagnosticsChanged)
        }
    }
    Connections {
        target: controls.clipboard
        function onChanged() { Qt.callLater(controls.clipboardDiagnosticsChanged) }
        function onCopied() { controls.close() }
    }
    Connections {
        target: controls.bridge
        function onSessionLockFinished(action, applied) {
            if (action !== controls.lockRequest) return
            controls.lockRequest = ""
            if (applied) controls.close()
            else controls.lockRejected = true
        }
    }

    function profileName(profile) {
        const names = {"power-saver": qsTr("Power Saver"), balanced: qsTr("Balanced"),
            performance: qsTr("Performance")}
        return names[profile] ?? ""
    }

    function rowFeedback(button) {
        return Qt.alpha(theme.tokens.colors.text, !button.enabled ? 0 : button.down ? 0.12 : button.hovered ? 0.06 : 0)
    }

    component ReceiptButton: Button {
        id: button
        property bool capsule: false
        property string targetRevision: ""
        property string revision: ""
        property string opening: ""
        property string pressReceipt: ""
        signal submit(bool accessible, string pressReceipt)
        Accessible.pressed: opening.length > 0
        onPressed: {
            pressReceipt = controls.bridge.captureInput()
            opening = pressReceipt.length ? controls.bridge.windowMenuOpening(controls) : ""
            revision = targetRevision
        }
        onCanceled: { opening = ""; pressReceipt = "" }
        onClicked: {
            const original = opening
            const press = pressReceipt
            opening = ""
            pressReceipt = ""
            // A resize can move a row away from a stationary pointer without a move event.
            if (original.length && original === controls.bridge.windowMenuOpening(controls)
                    && revision === targetRevision && contains(Qt.point(pressX, pressY)))
                submit(false, press)
        }
        Accessible.onPressAction: {
            if (enabled) submit(true, "")
        }
        background: Rectangle {
            radius: button.capsule ? height / 2 : theme.tokens.radius.small
            color: button.down || button.visualFocus || button.hovered || button.checked
                ? theme.tokens.colors.selection : theme.tokens.colors.header
            border.color: button.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Label {
            text: button.text
            textFormat: Text.PlainText
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            color: button.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
        }
    }

    component RadioAction: ReceiptButton {
        id: actionRow
        property bool radioSwitch: false
        Layout.fillWidth: true
        hoverEnabled: true
        horizontalPadding: 7
        verticalPadding: 4
        implicitHeight: Math.max(28, contentItem.implicitHeight + 2 * verticalPadding)
        Accessible.name: text
        background: Rectangle {
            radius: theme.tokens.radius.control
            color: controls.rowFeedback(actionRow)
            border.width: actionRow.visualFocus ? 2 : theme.highContrast ? 1 : 0
            border.color: actionRow.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Label {
            text: actionRow.text
            textFormat: Text.PlainText
            verticalAlignment: Text.AlignVCenter
            rightPadding: actionRow.radioSwitch ? 44 : 22
            elide: actionRow.radioSwitch ? Text.ElideMiddle : Text.ElideRight
            color: actionRow.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
            ControlGlyph {
                visible: !actionRow.radioSwitch
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                glyph: "disclosure"
                ink: theme.tokens.colors.muted
            }
            Luma.SwitchIndicator {
                appearance: theme
                checked: actionRow.checked
                hovered: actionRow.enabled && actionRow.hovered
                canAnimate: controls.opened
                visible: actionRow.radioSwitch
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                width: 34
                opacity: actionRow.enabled || theme.highContrast ? 1 : 0.55
            }
        }
    }

    component SoundButton: ReceiptButton {
        id: soundButton
        required property string operation
        background: Rectangle {
            radius: height / 2
            color: soundButton.down || soundButton.checked || soundButton.hovered
                ? theme.tokens.colors.selection
                : soundButton.operation === "select" && !theme.highContrast ? "transparent" : theme.tokens.colors.sidebar
            border.width: soundButton.visualFocus ? 2 : theme.highContrast ? 1 : 0
            border.color: soundButton.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        property string deviceIndex: ""
        targetRevision: operation === "devices" ? ""
            : operation === "select" ? controls.sound.selectionRevision : controls.sound.revision
        onSubmit: accessible => {
            if (operation === "devices") controls.devicesExpanded = !controls.devicesExpanded
            else if (operation === "select") controls.audio.selectOutput(controls, deviceIndex, accessible)
            else controls.audio.request(controls, operation, accessible)
        }
    }

    component VolumeStep: SoundButton {
        id: stepButton
        Layout.preferredWidth: 28
        Layout.preferredHeight: 28
        padding: 0
        contentItem: Item {
            Rectangle {
                id: bar
                anchors.centerIn: parent
                width: 12
                height: 2
                radius: 1
                color: stepButton.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
            }
            Rectangle {
                visible: stepButton.operation === "up"
                anchors.centerIn: parent
                width: bar.height
                height: bar.width
                radius: bar.radius
                color: bar.color
            }
        }
    }

    component SoundToggle: SoundButton {
        id: toggle
        // A new action needs a new hover. Never leave the previous label
        // floating over the panel after an input or a device update.
        property bool hintAllowed: false
        onHoveredChanged: hintAllowed = hovered
        onDownChanged: if (down) hintAllowed = false
        onTextChanged: hintAllowed = false
        Luma.WindowHint {
            appearance: theme
            // Keep the device hint clear of the volume track.
            y: toggle.operation === "devices" ? -height - 8 : toggle.height + 5
            visible: controls.opened && toggle.hovered && toggle.hintAllowed
            text: visible || toggle.hovered ? toggle.text : ""
        }
    }
    component AudioSlider: Control {
        id: slider
        Layout.fillWidth: true
        Layout.minimumWidth: 80
        implicitHeight: 32
        focusPolicy: Qt.StrongFocus
        readonly property real minimumValue: 0
        readonly property real maximumValue: 100
        readonly property real stepSize: 5
        readonly property real value: Math.max(minimumValue, Math.min(maximumValue, controls.sound.volume))
        // A device change invalidates the preview as well as the release.
        readonly property bool previewing: drag.opening.length > 0 && drag.revision === controls.sound.revision
        readonly property real position: (previewing ? drag.preview : value) / maximumValue
        readonly property int radius: 9
        Accessible.role: Accessible.Slider
        Accessible.name: qsTr("Output volume")
        Accessible.focusable: true
        Accessible.pressed: previewing
        Accessible.onIncreaseAction: controls.audio.request(controls, "up", true)
        Accessible.onDecreaseAction: controls.audio.request(controls, "down", true)
        Keys.onLeftPressed: controls.audio.request(controls, "down", false)
        Keys.onDownPressed: controls.audio.request(controls, "down", false)
        Keys.onRightPressed: controls.audio.request(controls, "up", false)
        Keys.onUpPressed: controls.audio.request(controls, "up", false)
        Keys.onPressed: event => {
            if (event.key !== Qt.Key_Home && event.key !== Qt.Key_End) return
            event.accepted = true
            controls.audio.setVolume(controls, event.key === Qt.Key_Home ? 0 : 100, false)
        }

        background: Rectangle {
            radius: height / 2
            color: "transparent"
            border.width: slider.visualFocus ? 2 : 0
            border.color: theme.tokens.colors.focus
        }
        Rectangle {
            id: track
            anchors.centerIn: parent
            width: slider.width
            height: 22
            radius: height / 2
            color: theme.tokens.colors.border
            readonly property bool dark: theme.scheme === "dark"
            gradient: theme.highContrast ? null : recessedTrack
            property Gradient recessedTrack: Gradient {
                GradientStop { position: 0; color: track.dark ? "#94000000" : "#6613233a" }
                GradientStop { position: 0.22; color: track.dark ? "#65000000" : "#4113233a" }
                GradientStop { position: 0.85; color: track.dark ? "#49000000" : "#2e13233a" }
                GradientStop { position: 1; color: track.dark ? "#1affffff" : "#2413233a" }
            }
            Rectangle {
                visible: slider.position > 0
                width: parent.height + (parent.width - parent.height) * slider.position
                height: parent.height
                radius: height / 2
                color: theme.highContrast ? theme.tokens.colors.accent
                    : controls.sound.muted ? theme.tokens.colors.muted : "#fdfdff"
                border.width: theme.highContrast ? 0 : 1
                border.color: "#22000000"
            }
            Rectangle {
                x: (track.width - width) * slider.position
                anchors.verticalCenter: parent.verticalCenter
                width: 2 * slider.radius
                height: width
                radius: slider.radius
                color: theme.highContrast ? theme.tokens.colors.surface : "white"
                gradient: theme.highContrast ? null : knobFinish
                property Gradient knobFinish: Gradient {
                    GradientStop { position: 0; color: "#ffffff" }
                    GradientStop { position: 0.45; color: "#fafbff" }
                    GradientStop { position: 0.9; color: "#dbe1eb" }
                    GradientStop { position: 1; color: "#f4f6fc" }
                }
                // Separate the white thumb from the white fill without
                // changing the pointer mapping at either end of the track.
                Rectangle {
                    visible: !theme.highContrast
                    z: -2
                    anchors.fill: parent
                    anchors.margins: -3
                    anchors.topMargin: -2
                    anchors.bottomMargin: -4
                    radius: height / 2
                    color: "#14051528"
                }
                Rectangle {
                    visible: !theme.highContrast
                    z: -1
                    anchors.fill: parent
                    anchors.margins: -1
                    anchors.topMargin: 0
                    anchors.bottomMargin: -2
                    radius: height / 2
                    color: "#34051528"
                }
                border.color: theme.highContrast || slider.previewing
                    ? theme.tokens.colors.accent : "#550e1c32"
                border.width: theme.highContrast || slider.previewing ? 2 : 1
            }
        }
        MouseArea {
            id: drag
            anchors.fill: parent
            property string revision: ""
            property string opening: ""
            property int preview: 0
            function percent(x) {
                return Math.round(100 * Math.max(0, Math.min(1, (x - slider.radius) / (width - 2 * slider.radius))))
            }
            onPressed: mouse => {
                opening = controls.bridge.captureInput() ? controls.bridge.windowMenuOpening(controls) : ""
                revision = controls.sound.revision
                preview = percent(mouse.x)
                slider.forceActiveFocus(Qt.MouseFocusReason)
            }
            onPositionChanged: mouse => { if (opening.length) preview = percent(mouse.x) }
            onCanceled: opening = ""
            onReleased: mouse => {
                const original = opening
                opening = ""
                if (original.length && original === controls.bridge.windowMenuOpening(controls)
                        && revision === controls.sound.revision)
                    controls.audio.setVolume(controls, percent(mouse.x), false)
            }
        }
    }

    readonly property var mainLabels: [controlTitle.text, soundTitle.text, displayTitle.text,
        powerTitle.text, networkTitle.text, bluetoothTitle.text, clipboardButton.text]
    // Keep the outer arc concentric with the inset tiles, including the
    // compositor blur mask. Restore the shared menu radius on dismissal.
    readonly property int frameRadius: theme.highContrast ? theme.tokens.radius.panel
        : theme.tokens.radius.large + padding
    readonly property int presentedRadius: visible ? frameRadius : 0
    onPresentedRadiusChanged: bridge.setPopupRadius("controls", presentedRadius)
    background: PopupBackdrop {
        appearance: theme
        reflectedEdge: true
        radius: controls.frameRadius
    }
    contentItem: Item {
        // Keep Stop reachable in one Tab while sharing, including from a
        // fullscreen app. Otherwise retain the usual first audio control.
        Keys.onTabPressed: event => {
            event.accepted = activeFocus && controlPage.visible && (stopSharingButton.visible || volumeSlider.visible)
            if (!event.accepted) return
            if (stopSharingButton.visible)
                stopSharingButton.forceActiveFocus(Qt.TabFocusReason)
            else
                (volumeDown.enabled ? volumeDown : volumeSlider).forceActiveFocus(Qt.TabFocusReason)
        }
        implicitWidth: viewport.implicitWidth
        implicitHeight: viewport.implicitHeight
        Flickable {
            id: viewport
            readonly property int edgeDepth: theme.highContrast ? 0 : Math.min(10, Math.floor(height / 8))
            implicitWidth: controls.activePage?.implicitWidth ?? 0
            implicitHeight: controls.activePage?.implicitHeight ?? 0
            width: parent.width
            // The popup can apply a native configure while the content item still
            // has its previous height. Keep the viewport tied to the current limit.
            height: Math.min(implicitHeight, Math.max(0, controls.heightLimit - controls.topPadding - controls.bottomPadding))
            contentWidth: width
            contentHeight: implicitHeight
            clip: true
            interactive: contentHeight > height
            acceptedButtons: Qt.NoButton
            flickableDirection: Flickable.VerticalFlick
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar { id: scrollIndicator; policy: ScrollBar.AsNeeded }
            onHeightChanged: Qt.callLater(controls.revealFocusedControl)
            onContentHeightChanged: Qt.callLater(controls.revealFocusedControl)
            onContentYChanged: if (controls.opened) Qt.callLater(controls.clipboardDiagnosticsChanged)
        }
        component ScrollEdge: Rectangle {
            width: viewport.width - scrollIndicator.width
            height: viewport.edgeDepth
            Accessible.ignored: true
            gradient: Gradient {
                GradientStop { position: 0; color: Qt.alpha(theme.tokens.colors.panel, 0.94) }
                GradientStop { position: 1; color: Qt.alpha(theme.tokens.colors.panel, 0) }
            }
        }
        ScrollEdge {
            visible: viewport.interactive && !viewport.atYBeginning
        }
        ScrollEdge {
            visible: viewport.interactive && !viewport.atYEnd
            y: viewport.height - height
            rotation: 180
        }
    }
    ClipboardHistoryPage {
        id: clipboardPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.clipboardOpen
        controller: controls.clipboard
        listHeightLimit: Math.min(170, Math.max(34, controls.bridge.outputHeight - 244))
        onDiagnosticsChanged: Qt.callLater(controls.clipboardDiagnosticsChanged)
        onBack: {
            controls.closeClipboard()
            clipboardButton.forceActiveFocus(Qt.TabFocusReason)
        }
    }
    ColumnLayout {
        id: powerPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.powerOpen
        spacing: theme.tokens.space.sm
        Luma.PowerStatusLabel {
            id: powerSummary
            Layout.fillWidth: true
            supply: controls.supply
            font.bold: true
            color: supply.warning >= 3 ? theme.tokens.colors.errorStrong : theme.tokens.colors.text
            Accessible.role: Accessible.StaticText
        }
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: 7
            radius: height / 2
            color: theme.tokens.colors.border
            visible: controls.supply.status === "ready" && controls.supply.percentage >= 0
            Rectangle {
                width: visible ? parent.width * controls.supply.percentage / 100 : 0
                height: parent.height
                radius: parent.radius
                color: controls.supply.warning >= 3 ? theme.tokens.colors.errorStrong
                    : controls.supply.state === 1 ? "#30b957" : theme.tokens.colors.accent
            }
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            text: powerSummary.sourceText
            color: theme.tokens.colors.text
            wrapMode: Text.WordWrap
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            text: powerSummary.estimateText
            color: theme.tokens.colors.muted
            wrapMode: Text.WordWrap
        }
        Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: theme.tokens.colors.border }
        ReceiptButton {
            id: powerBack
            capsule: true
            text: qsTr("Back to Control Center")
            Keys.onPressed: event => {
                if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
                event.accepted = true
                if (!event.isAutoRepeat) powerBack.click()
            }
            onSubmit: {
                controls.panelShortcut = ""
                controls.contentItem.forceActiveFocus()
            }
        }
    }

    ColumnLayout {
        id: networksPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.networksOpen && !controls.joinOpen
        spacing: theme.tokens.space.sm
        property string selectedPath: ""
        property string selectedNetwork: ""
        readonly property var adapters: controls.wifiNetworks.adapters
        readonly property var adapter: adapters.find(item => item.path === selectedPath) ?? adapters[0] ?? null
        function reveal(item) {
            const flick = networksScroll.contentItem
            const at = item.mapToItem(networkRows, 0, 0).y
            if (at < flick.contentY) flick.contentY = at
            else if (at + item.height > flick.contentY + flick.height)
                flick.contentY = at + item.height - flick.height
        }

        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: networksBack
                capsule: true
                Keys.onPressed: event => {
                    if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
                    event.accepted = true
                    if (!event.isAutoRepeat) networksBack.click()
                }
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Control Center")
                onSubmit: {
                    controls.panelShortcut = ""
                    controls.closeNetworks()
                    if (networksEntry.visible) networksEntry.forceActiveFocus(Qt.TabFocusReason)
                    else controls.contentItem.forceActiveFocus()
                }
            }
            Label {
                text: qsTr("Wi-Fi Networks")
                Accessible.role: Accessible.Heading
                color: theme.tokens.colors.text
                font.bold: true
            }
        }
        Label {
            Layout.fillWidth: true
            visible: networksPage.adapter !== null
            text: networksPage.adapter ? qsTr("Adapter · %1").arg(networksPage.adapter.name) : ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: theme.tokens.colors.muted
        }
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                capsule: true
                text: qsTr("Next Adapter")
                visible: networksPage.adapters.length > 1
                enabled: !controls.wifiNetworks.busy
                onSubmit: {
                    const rows = networksPage.adapters
                    const selected = rows.findIndex(item => item.path === networksPage.adapter.path)
                    networksPage.selectedPath = rows[(selected + 1) % rows.length].path
                    networksPage.selectedNetwork = ""
                }
            }
            ReceiptButton {
                capsule: true
                Layout.fillWidth: true
                text: qsTr("Scan")
                visible: networksPage.adapter !== null
                enabled: controls.wifiNetworks.writable && (networksPage.adapter?.canScan ?? false)
                    && !controls.wifiNetworks.busy
                targetRevision: [controls.wifiNetworks.revision, networksPage.adapter?.path ?? ""].join("/")
                onSubmit: accessible => controls.network.networks.requestScan(
                    controls, networksPage.adapter.path, controls.wifiNetworks.revision, accessible)
            }
        }
        ReceiptButton {
            capsule: true
            Layout.fillWidth: true
            visible: controls.wifiNetworks.writable && networksPage.adapter !== null
            enabled: (networksPage.adapter?.canScan ?? false) && !controls.wifiNetworks.busy
            text: qsTr("Join Hidden Network…")
            targetRevision: [controls.wifiNetworks.revision, networksPage.adapter?.path ?? ""].join("/")
            onSubmit: joinPage.openFor(networksPage.adapter.path, null)
        }
        Label {
            id: networksMessage
            Layout.fillWidth: true
            visible: text.length > 0
            wrapMode: Text.WordWrap
            text: {
                const current = controls.wifiNetworks
                const state = current.operationPath && networksPage.adapter
                    && current.operationPath !== networksPage.adapter.path
                    ? "ready" : current.state
                if (state === "loading") return qsTr("Loading Wi-Fi networks…")
                if (state === "off") return qsTr("Wi-Fi is off or hardware blocked.")
                if (state === "unavailable") return qsTr("Wi-Fi networks unavailable.")
                if (state === "scanning") return qsTr("Scanning for Wi-Fi networks…")
                if (state === "denied") return qsTr("Permission denied for Wi-Fi scans.")
                if (state === "changed") return qsTr("Wi-Fi adapter changed. Try scanning again.")
                if (state === "failed") return qsTr("Could not scan for Wi-Fi networks.")
                if (state === "timeout") return qsTr("Wi-Fi scan timed out.")
                if (state === "connecting") return qsTr("Connecting to Wi-Fi…")
                if (state === "connected") return qsTr("Wi-Fi connection active.")
                if (state === "connection_denied") return qsTr("Permission denied for this Wi-Fi connection.")
                if (state === "connection_failed") return qsTr("Could not connect to Wi-Fi.")
                if (state === "connection_timeout") return qsTr("Wi-Fi connection timed out.")
                if (state === "connection_changed") return qsTr("Wi-Fi network or saved profile changed. Try again.")
                if (state === "disconnecting") return qsTr("Disconnecting from Wi-Fi…")
                if (state === "disconnected") return qsTr("Selected Wi-Fi connection ended.")
                if (state === "disconnect_denied") return qsTr("Permission denied for disconnecting Wi-Fi.")
                if (state === "disconnect_failed") return qsTr("Could not disconnect from Wi-Fi.")
                if (state === "disconnect_timeout") return qsTr("Wi-Fi disconnection timed out.")
                if (state === "disconnect_changed") return qsTr("Active Wi-Fi connection changed. Try again.")
                if (!networksPage.adapter?.networks.length) return qsTr("No Wi-Fi networks found.")
                if (state === "finished") return qsTr("Wi-Fi scan complete.")
                return ""
            }
            color: theme.tokens.colors.muted
            onTextChanged: if (networksPage.visible && networksMessage.text.length)
                Accessible.announce(networksMessage.text, Accessible.Polite)
        }
        ScrollView {
            id: networksScroll
            Layout.fillWidth: true
            visible: (networksPage.adapter?.networks.length ?? 0) > 0
            Layout.preferredHeight: Math.min(networkRows.implicitHeight, 220,
                Math.max(40, controls.bridge.outputHeight - 210))
            contentWidth: availableWidth
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            Column {
                id: networkRows
                width: networksScroll.availableWidth
                spacing: theme.tokens.space.sm
                Repeater {
                    model: networksPage.adapter?.networks ?? []
                    Column {
                        id: networkRow
                        required property var modelData
                        width: networkRows.width
                        spacing: theme.tokens.space.xs
                        readonly property bool expanded: networksPage.selectedNetwork === modelData.token
                        RowLayout {
                            width: parent.width
                            Rectangle {
                                Layout.preferredWidth: 26
                                Layout.preferredHeight: 26
                                radius: 13
                                color: networkRow.modelData.connected ? theme.tokens.colors.accent : "transparent"
                                NetworkSymbol {
                                    anchors.centerIn: parent
                                    glyph: "wifi"
                                    signalPercent: networkRow.modelData.strength
                                    ink: networkRow.modelData.connected ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                }
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                spacing: 1
                                Label {
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    text: networkRow.modelData.name
                                    textFormat: Text.PlainText
                                    elide: Text.ElideMiddle
                                    font.weight: networkRow.modelData.connected ? Font.DemiBold : Font.Medium
                                    color: theme.tokens.colors.text
                                    Accessible.name: text + " · " + networkDetails.text
                                }
                                Label {
                                    id: networkDetails
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    text: (networkRow.modelData.protected ? qsTr("Protected") : qsTr("Open"))
                                        + " · " + (networkRow.modelData.strength >= 0
                                            ? networkRow.modelData.strength + "%" : qsTr("Signal unavailable"))
                                        + (networkRow.modelData.connected ? qsTr(" · Connected") : "")
                                    textFormat: Text.PlainText
                                    wrapMode: Text.WordWrap
                                    font.pixelSize: theme.tokens.font.small
                                    color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.muted
                                    Accessible.ignored: true
                                }
                            }
                            ReceiptButton {
                                capsule: true
                                id: profileListButton
                                visible: networkRow.modelData.profiles.length > 0
                                enabled: !controls.wifiNetworks.busy
                                text: networkRow.expanded ? qsTr("Hide Profiles") : qsTr("Saved Profiles…")
                                Accessible.name: qsTr("Saved profiles for %1 (%2)").arg(networkRow.modelData.name)
                                    .arg(networkRow.modelData.protected ? qsTr("Protected") : qsTr("Open"))
                                targetRevision: networkRow.modelData.token
                                onSubmit: networksPage.selectedNetwork = networkRow.expanded ? "" : networkRow.modelData.token
                                onActiveFocusChanged: if (activeFocus) networksPage.reveal(profileListButton)
                            }
                            ReceiptButton {
                                capsule: true
                                id: joinEntry
                                visible: networkRow.modelData.joinMode.length > 0
                                enabled: !controls.wifiNetworks.busy && (networksPage.adapter?.canScan ?? false)
                                text: qsTr("Join…")
                                Accessible.name: qsTr("Join %1").arg(networkRow.modelData.name)
                                targetRevision: [controls.wifiNetworks.revision, networksPage.adapter?.path ?? "",
                                    networkRow.modelData.token].join("/")
                                onSubmit: joinPage.openFor(networksPage.adapter.path, networkRow.modelData)
                                onActiveFocusChanged: if (activeFocus) networksPage.reveal(joinEntry)
                            }
                            ReceiptButton {
                                capsule: true
                                id: disconnectEntry
                                visible: controls.wifiNetworks.writable && networkRow.modelData.disconnectToken.length > 0
                                enabled: !controls.wifiNetworks.busy
                                text: qsTr("Disconnect")
                                Accessible.name: qsTr("Disconnect %1").arg(networkRow.modelData.name)
                                targetRevision: [controls.wifiNetworks.revision, networksPage.adapter?.path ?? "",
                                    networkRow.modelData.disconnectToken].join("/")
                                onSubmit: accessible => {
                                    if (controls.network.networks.requestDisconnect(controls, networksPage.adapter.path,
                                            networkRow.modelData.disconnectToken, controls.wifiNetworks.revision, accessible))
                                        networksBack.forceActiveFocus(Qt.TabFocusReason)
                                }
                                onActiveFocusChanged: if (activeFocus) networksPage.reveal(disconnectEntry)
                            }
                        }
                        Repeater {
                            model: networkRow.expanded ? networkRow.modelData.profiles : []
                            ReceiptButton {
                                id: profileButton
                                required property var modelData
                                width: networkRow.width
                                enabled: controls.wifiNetworks.writable && !controls.wifiNetworks.busy
                                text: qsTr("Connect with %1").arg(modelData.name)
                                targetRevision: [controls.wifiNetworks.revision, networksPage.adapter?.path ?? "",
                                    modelData.token].join("/")
                                contentItem: Label {
                                    text: profileButton.text
                                    textFormat: Text.PlainText
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    elide: Text.ElideRight
                                    color: theme.tokens.colors.text
                                }
                                onSubmit: accessible => controls.network.networks.requestConnect(
                                    controls, networksPage.adapter.path, modelData.token,
                                    controls.wifiNetworks.revision, accessible)
                                onActiveFocusChanged: if (activeFocus) networksPage.reveal(profileButton)
                            }
                        }
                    }
                }
            }
        }
    }
    ColumnLayout {
        id: savedNetworksPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.savedNetworksOpen
        spacing: theme.tokens.space.sm
        property string token: ""
        property string name: ""
        property string ssid: ""
        property string revision: ""
        property string selectedPath: ""
        readonly property var adapters: controls.wifiNetworks.savedAdapters
        readonly property var adapter: adapters.find(item => item.path === selectedPath) ?? adapters[0] ?? null
        readonly property string adapterPath: adapter?.path ?? ""
        readonly property bool confirming: token.length > 0
        readonly property bool current: confirming && revision === controls.wifiNetworks.revision
            && controls.wifiNetworks.saved.some(profile => profile.token === token)

        function clearConfirmation() {
            controls.network.networks.cancelForget()
            token = ""
            name = ""
            ssid = ""
            revision = ""
        }

        function choose(profile, accessible) {
            const version = controls.wifiNetworks.revision
            if (controls.network.networks.prepareForget(controls, profile.token, version, accessible)) {
                name = profile.name
                ssid = profile.ssid
                revision = version
                token = profile.token
                keepNetwork.forceActiveFocus(Qt.TabFocusReason)
            }
        }

        function reveal(row) {
            const flick = savedNetworksScroll.contentItem
            const at = row.y
            if (at < flick.contentY) flick.contentY = at
            else if (at + row.height > flick.contentY + flick.height)
                flick.contentY = at + row.height - flick.height
        }

        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: savedNetworksBack
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Control Center")
                onSubmit: {
                    controls.closeSavedNetworks()
                    const entry = networkTile.visible ? networkTile : savedNetworksEntry
                    entry.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            Label {
                text: qsTr("Saved Wi-Fi Networks")
                Accessible.role: Accessible.Heading
                color: theme.tokens.colors.text
                font.bold: true
            }
        }
        RowLayout {
            visible: !savedNetworksPage.confirming && savedNetworksPage.adapter !== null
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                text: savedNetworksPage.adapter ? qsTr("Adapter · %1").arg(savedNetworksPage.adapter.name) : ""
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: theme.tokens.colors.muted
            }
            ReceiptButton {
                visible: savedNetworksPage.adapters.length > 1
                enabled: !controls.wifiNetworks.busy
                text: qsTr("Next Adapter")
                targetRevision: [controls.wifiNetworks.revision, savedNetworksPage.adapterPath].join("/")
                onSubmit: {
                    const rows = savedNetworksPage.adapters
                    const selected = rows.findIndex(item => item.path === savedNetworksPage.adapterPath)
                    savedNetworksPage.selectedPath = rows[(selected + 1) % rows.length].path
                }
            }
        }
        Label {
            id: savedNetworksMessage
            Layout.fillWidth: true
            visible: !savedNetworksPage.confirming && text.length > 0
            wrapMode: Text.WordWrap
            text: {
                const state = controls.wifiNetworks.state
                if (state === "loading") return qsTr("Loading saved Wi-Fi networks…")
                if (state === "unavailable" || state === "off") return qsTr("Saved Wi-Fi networks unavailable.")
                if (state === "forgetting") return qsTr("Forgetting Wi-Fi profile…")
                if (state === "forgotten") return qsTr("Wi-Fi profile removed.")
                if (state === "forget_denied") return qsTr("Permission denied for removing this Wi-Fi profile.")
                if (state === "forget_failed") return qsTr("Could not remove the Wi-Fi profile.")
                if (state === "forget_timeout") return qsTr("Could not confirm removal of the Wi-Fi profile.")
                if (state === "forget_changed") return qsTr("Saved Wi-Fi profile changed. Choose it again.")
                if (!controls.wifiNetworks.operationPath || controls.wifiNetworks.operationPath === savedNetworksPage.adapterPath) {
                    if (state === "connecting") return qsTr("Connecting to Wi-Fi…")
                    if (state === "connected") return qsTr("Wi-Fi connection active.")
                    if (state === "connection_denied") return qsTr("Permission denied for this Wi-Fi connection.")
                    if (state === "connection_failed") return qsTr("Could not connect to Wi-Fi.")
                    if (state === "connection_timeout") return qsTr("Wi-Fi connection timed out.")
                }
                if (state === "connection_changed") return qsTr("Wi-Fi adapter or saved profile changed. Try again.")
                if (!savedNetworksPage.adapter && controls.wifiNetworks.saved.some(item => item.hidden))
                    return qsTr("A managed Wi-Fi adapter is required to connect.")
                return controls.wifiNetworks.saved.length ? "" : qsTr("No saved Wi-Fi networks.")
            }
            color: theme.tokens.colors.muted
            onTextChanged: if (savedNetworksPage.visible && visible)
                Accessible.announce(text, Accessible.Polite)
        }
        ScrollView {
            id: savedNetworksScroll
            visible: !savedNetworksPage.confirming && controls.wifiNetworks.saved.length > 0
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(savedNetworkRows.implicitHeight, 220,
                Math.max(40, controls.bridge.outputHeight - 180))
            contentWidth: availableWidth
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            Column {
                id: savedNetworkRows
                width: savedNetworksScroll.availableWidth
                spacing: theme.tokens.space.xs
                Repeater {
                    model: controls.wifiNetworks.saved
                    RowLayout {
                        id: savedRow
                        required property var modelData
                        width: savedNetworkRows.width
                        readonly property bool connected: modelData.connectedAdapters.includes(savedNetworksPage.adapterPath)
                        Label {
                            Layout.fillWidth: true
                            text: savedRow.modelData.name === savedRow.modelData.ssid ? savedRow.modelData.name
                                : qsTr("%1 · %2").arg(savedRow.modelData.name).arg(savedRow.modelData.ssid)
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            color: theme.tokens.colors.text
                        }
                        ReceiptButton {
                            visible: savedRow.modelData.hidden
                            enabled: !controls.wifiNetworks.busy && !savedRow.connected
                                && savedRow.modelData.availableAdapters.includes(savedNetworksPage.adapterPath)
                            text: savedRow.connected ? qsTr("Connected") : qsTr("Connect")
                            Accessible.name: savedRow.connected ? qsTr("Connected to %1").arg(savedRow.modelData.name)
                                : qsTr("Connect to %1").arg(savedRow.modelData.name)
                            targetRevision: [controls.wifiNetworks.revision, savedNetworksPage.adapterPath,
                                savedRow.modelData.token].join("/")
                            onSubmit: accessible => {
                                if (controls.network.networks.requestSavedReconnect(
                                        controls, savedNetworksPage.adapterPath, savedRow.modelData.token,
                                        controls.wifiNetworks.revision, accessible))
                                    savedNetworksBack.forceActiveFocus(Qt.TabFocusReason)
                            }
                            onActiveFocusChanged: if (activeFocus) savedNetworksPage.reveal(savedRow)
                        }
                        ReceiptButton {
                            id: forgetEntry
                            text: qsTr("Forget…")
                            Accessible.name: qsTr("Forget %1").arg(savedRow.modelData.name)
                            enabled: !controls.wifiNetworks.busy
                            targetRevision: [controls.wifiNetworks.revision, savedRow.modelData.token].join("/")
                            onSubmit: accessible => savedNetworksPage.choose(savedRow.modelData, accessible)
                            onActiveFocusChanged: if (activeFocus) savedNetworksPage.reveal(savedRow)
                        }
                    }
                }
            }
        }
        Label {
            visible: savedNetworksPage.confirming
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: qsTr("Forget %1 (%2)?").arg(savedNetworksPage.name).arg(savedNetworksPage.ssid)
            color: theme.tokens.colors.text
        }
        Label {
            visible: savedNetworksPage.confirming
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: savedNetworksPage.current
                ? qsTr("This removes the saved settings for this profile. Devices using it may disconnect.")
                : qsTr("Saved Wi-Fi profile changed. Choose it again.")
            color: theme.tokens.colors.muted
        }
        RowLayout {
            visible: savedNetworksPage.confirming
            Layout.fillWidth: true
            ReceiptButton {
                id: keepNetwork
                text: qsTr("Keep Network")
                onSubmit: {
                    savedNetworksPage.clearConfirmation()
                    savedNetworksBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            Item { Layout.fillWidth: true }
            ReceiptButton {
                text: qsTr("Forget Network")
                enabled: savedNetworksPage.current && !controls.wifiNetworks.busy
                targetRevision: [savedNetworksPage.revision, savedNetworksPage.token].join("/")
                onSubmit: accessible => {
                    if (controls.network.networks.requestForget(controls, savedNetworksPage.token,
                            savedNetworksPage.revision, accessible)) {
                        savedNetworksPage.clearConfirmation()
                        savedNetworksBack.forceActiveFocus(Qt.TabFocusReason)
                    }
                }
            }
        }
    }
    ColumnLayout {
        id: joinPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.joinOpen
        spacing: theme.tokens.space.sm
        property string path: ""
        property string token: ""
        property string revision: ""
        property string opening: ""
        property bool hidden: false
        property string networkName: ""
        property string mode: ""
        property string entered: ""
        property string identity: ""
        property string server: ""
        property bool remember: false
        property bool rejected: false
        property int editRevision: 0
        readonly property bool enterprise: mode === "wpa-eap"
        readonly property bool passwordRequired: mode === "wpa-psk" || mode === "sae" || enterprise
        readonly property bool current: visible && controls.wifiNetworks.revision === revision
            && controls.wifiNetworks.adapters.some(adapter => adapter.path === path && adapter.canScan
                && (hidden || adapter.networks.some(row => row.token === token && row.joinMode === mode)))
        readonly property bool passwordValid: mode === "" ? false : mode === "wpa-psk"
            ? /^([ -~]{8,63}|[a-fA-F0-9]{64})$/.test(entered)
            : passwordRequired ? entered.length > 0 : entered.length === 0
        readonly property bool ssidValid: !hidden || validSsid(hiddenSsid.text)
        readonly property bool loginValid: !enterprise || (controls.network.networks.enterpriseTrustAvailable
            && controls.network.networks.enterpriseLoginValid(identity, server))
        onCurrentChanged: {
            if (!current) {
                clearLogin()
                hiddenSsid.text = ""
            }
        }
        onModeChanged: { clearLogin(); rejected = false }
        onEnteredChanged: edited()
        onIdentityChanged: edited()
        onServerChanged: edited()

        function edited() {
            editRevision += 1
            rejected = false
        }
        function clearLogin() {
            entered = ""
            identity = ""
            server = ""
        }

        function validSsid(name) {
            if (!name.length || name.includes("\x00")) return false
            try {
                return encodeURIComponent(name).match(/%[0-9a-f]{2}|./gi).length <= 32
            } catch (error) {
                return false
            }
        }
        function openFor(adapter, network) {
            opening = controls.bridge.windowMenuOpening(controls)
            if (!opening.length) return
            path = adapter
            hidden = network === null
            token = hidden ? "" : network.token
            revision = controls.wifiNetworks.revision
            networkName = hidden ? "" : network.name
            mode = hidden ? "" : network.joinMode
            controls.joinOpen = true
            if (hidden) hiddenSsid.forceActiveFocus(Qt.TabFocusReason)
            else if (enterprise) wifiIdentity.forceActiveFocus(Qt.TabFocusReason)
            else if (passwordRequired) wifiPassword.forceActiveFocus(Qt.TabFocusReason)
            else joinConfirm.forceActiveFocus(Qt.TabFocusReason)
        }
        function close() {
            clearLogin()
            remember = false
            rejected = false
            hiddenSsid.text = ""
            controls.joinOpen = false
            opening = ""
        }
        function submit(accessible) {
            if (!current || !ssidValid || !passwordValid || !loginValid || controls.wifiNetworks.busy) return
            const submitted = hidden
                ? controls.network.networks.requestHiddenJoin(
                    controls, path, revision, opening, hiddenSsid.text, mode, entered, identity, server,
                    remember, accessible)
                : controls.network.networks.requestJoin(
                    controls, path, token, revision, opening, entered, identity, server, remember, accessible)
            entered = ""
            if (submitted) {
                close()
                networksBack.forceActiveFocus(Qt.TabFocusReason)
            } else {
                rejected = true
            }
        }
        function edit(event) {
            let first = wifiPassword.selectionStart
            let last = wifiPassword.selectionEnd
            let addition = ""
            if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                submit(false)
                event.accepted = true
                return
            }
            if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) {
                if ([Qt.Key_C, Qt.Key_X, Qt.Key_V].includes(event.key)) event.accepted = true
                return
            }
            if (event.key === Qt.Key_Backspace) {
                if (first === last) {
                    first = Math.max(0, first - 1)
                    const code = entered.charCodeAt(first)
                    if (first > 0 && code >= 0xdc00 && code <= 0xdfff) first -= 1
                }
            } else if (event.key === Qt.Key_Delete) {
                if (first === last) {
                    const code = entered.charCodeAt(last)
                    last = Math.min(entered.length, last + (code >= 0xd800 && code <= 0xdbff ? 2 : 1))
                }
            } else {
                if (!event.text.length || /[\x00-\x1f\x7f]/.test(event.text)
                        || (mode === "wpa-psk" && !/^[ -~]+$/.test(event.text))) return
                addition = event.text
            }
            const next = entered.slice(0, first) + addition + entered.slice(last)
            if (next.length <= (mode === "wpa-psk" ? 64 : enterprise ? 512 : Infinity)) {
                entered = next
                wifiPassword.cursorPosition = first + addition.length
            }
            event.accepted = true
        }

        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Wi-Fi networks")
                onSubmit: {
                    joinPage.close()
                    networksBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            Label {
                text: joinPage.hidden ? qsTr("Join Hidden Network") : qsTr("Join Wi-Fi Network")
                color: theme.tokens.colors.text
                font.bold: true
                Accessible.role: Accessible.Heading
            }
        }
        Label {
            Layout.fillWidth: true
            visible: !joinPage.hidden
            text: joinPage.networkName
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: theme.tokens.colors.text
        }
        Label {
            Layout.fillWidth: true
            visible: !joinPage.hidden
            text: joinPage.mode === "sae" ? qsTr("WPA3 Personal")
                : joinPage.mode === "wpa-psk" ? qsTr("WPA2 Personal")
                : joinPage.enterprise ? qsTr("WPA Enterprise (PEAP)")
                : joinPage.mode === "owe" ? qsTr("Enhanced Open") : qsTr("Open network")
            color: theme.tokens.colors.muted
        }
        TextField {
            id: hiddenSsid
            Layout.fillWidth: true
            visible: joinPage.hidden && joinPage.current
            maximumLength: 128
            placeholderText: qsTr("Network name (SSID)")
            Accessible.name: placeholderText
            onTextChanged: joinPage.rejected = false
        }
        Label {
            visible: joinPage.hidden
            text: qsTr("Security")
            color: theme.tokens.colors.muted
        }
        GridLayout {
            Layout.fillWidth: true
            visible: joinPage.hidden && joinPage.current
            columns: 2
            Repeater {
                model: [
                    {name: qsTr("Open"), mode: "open"}, {name: qsTr("Enhanced Open"), mode: "owe"},
                    {name: qsTr("WPA2 Personal"), mode: "wpa-psk"}, {name: qsTr("WPA3 Personal"), mode: "sae"},
                    {name: qsTr("WPA Enterprise (PEAP)"), mode: "wpa-eap"}
                ]
                ReceiptButton {
                    required property var modelData
                    Layout.fillWidth: true
                    Layout.columnSpan: modelData.mode === "wpa-eap" ? 2 : 1
                    text: modelData.name
                    checked: joinPage.mode === modelData.mode
                    Accessible.role: Accessible.RadioButton
                    Accessible.checkable: true
                    Accessible.checked: checked
                    onSubmit: joinPage.mode = modelData.mode
                }
            }
        }
        TextField {
            id: wifiIdentity
            Layout.fillWidth: true
            visible: joinPage.enterprise && joinPage.current
            maximumLength: 512
            placeholderText: qsTr("Wi-Fi username")
            Accessible.name: placeholderText
            text: joinPage.identity
            onTextEdited: joinPage.identity = text
        }
        TextField {
            Layout.fillWidth: true
            visible: joinPage.enterprise && joinPage.current
            maximumLength: 253
            placeholderText: qsTr("Authentication server domain")
            Accessible.name: placeholderText
            text: joinPage.server
            onTextEdited: joinPage.server = text
        }
        TextField {
            id: wifiPassword
            Layout.fillWidth: true
            visible: joinPage.passwordRequired && joinPage.current
            placeholderText: qsTr("Wi-Fi password")
            Accessible.name: placeholderText
            Accessible.role: Accessible.EditableText
            Accessible.passwordEdit: true
            // Keep the raw value outside the edit control and its accessibility events.
            readOnly: true
            selectByMouse: true
            inputMethodHints: Qt.ImhSensitiveData | Qt.ImhNoPredictiveText
            text: "•".repeat(joinPage.entered.length)
            Keys.onPressed: event => joinPage.edit(event)
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            wrapMode: Text.WordWrap
            text: !joinPage.current ? qsTr("Wi-Fi network changed. Choose it again.")
                : joinPage.rejected ? qsTr("Could not submit the Wi-Fi connection.")
                : joinPage.hidden && hiddenSsid.text.length && !joinPage.ssidValid
                    ? qsTr("Use a network name between 1 and 32 UTF-8 bytes.")
                : joinPage.mode === "wpa-psk" && joinPage.entered.length && !joinPage.passwordValid
                    ? qsTr("Use 8–63 ASCII characters or 64 hexadecimal digits.")
                : joinPage.enterprise && !controls.network.networks.enterpriseTrustAvailable
                    ? qsTr("System CA certificates are unavailable.")
                : joinPage.enterprise
                    ? qsTr("Enter the exact server domain from your network administrator.") : ""
            color: theme.tokens.colors.muted
        }
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                text: qsTr("Remember Network")
                checked: joinPage.remember
                enabled: joinPage.current
                Accessible.role: Accessible.CheckBox
                Accessible.checkable: true
                Accessible.checked: checked
                onSubmit: joinPage.remember = !joinPage.remember
            }
            Item { Layout.fillWidth: true }
            ReceiptButton {
                id: joinConfirm
                text: qsTr("Connect")
                enabled: joinPage.current && joinPage.ssidValid && joinPage.passwordValid
                    && joinPage.loginValid && !controls.wifiNetworks.busy
                targetRevision: JSON.stringify([joinPage.revision, joinPage.token, joinPage.hidden,
                    hiddenSsid.text, joinPage.mode, joinPage.remember, joinPage.editRevision])
                onSubmit: accessible => joinPage.submit(accessible)
            }
        }
    }
    ColumnLayout {
        id: bluetoothPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.bluetoothOpen && !controls.discoveryOpen && !controls.pairedOpen
        spacing: theme.tokens.space.sm
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: bluetoothBack
                capsule: true
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Control Center")
                onSubmit: {
                    controls.bluetoothOpen = false
                    if (bluetoothButton.visible) bluetoothButton.forceActiveFocus(Qt.TabFocusReason)
                    else controls.contentItem.forceActiveFocus()
                }
            }
            Label {
                text: qsTr("Bluetooth adapters")
                color: theme.tokens.colors.text
                font.pixelSize: theme.tokens.font.subtitle
                font.bold: true
                Accessible.role: Accessible.Heading
            }
        }
        ScrollView {
            id: adapterScroll
            padding: 6
            background: TileSurface {}
            visible: controls.radio.adapterCount > 0
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(adapterRows.implicitHeight + topPadding + bottomPadding, 220,
                Math.max(40, controls.bridge.outputHeight - 200))
            contentWidth: availableWidth
            clip: true
            focusPolicy: Qt.NoFocus
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            Column {
                id: adapterRows
                width: adapterScroll.availableWidth
                spacing: theme.tokens.space.xs
                Repeater {
                    model: controls.bluetooth.adapters
                    RowLayout {
                        id: adapterRow
                        required property var bluetoothAdapter
                        readonly property string adapterName: bluetoothAdapter.name
                            ? qsTr("%1 (%2)").arg(bluetoothAdapter.name).arg(bluetoothAdapter.label)
                            : bluetoothAdapter.label
                        width: adapterRows.width
                        function reveal() {
                            const flick = adapterScroll.contentItem
                            if (y < flick.contentY) flick.contentY = y
                            else if (y + height > flick.contentY + flick.height) flick.contentY = y + height - flick.height
                        }
                        RadioAction {
                            radioSwitch: true
                            Layout.minimumWidth: 56
                            text: checked ? qsTr("%1 · On").arg(adapterRow.adapterName)
                                : qsTr("%1 · Off").arg(adapterRow.adapterName)
                            checked: adapterRow.bluetoothAdapter.powered
                            targetRevision: controls.radio.revision ?? ""
                            enabled: !controls.discovery.active
                            Accessible.name: adapterRow.adapterName
                            Accessible.role: Accessible.CheckBox
                            Accessible.checkable: true
                            Accessible.checked: checked
                            onSubmit: accessible => controls.bluetooth.togglePower(
                                controls, adapterRow.bluetoothAdapter.id, targetRevision, accessible)
                            onActiveFocusChanged: if (activeFocus) adapterRow.reveal()
                        }
                        ReceiptButton {
                            capsule: true
                            text: qsTr("Scan")
                            enabled: adapterRow.bluetoothAdapter.powered && !controls.discovery.active
                                && !controls.radio.changing
                            Accessible.name: qsTr("Scan with %1").arg(adapterRow.adapterName)
                            targetRevision: controls.radio.revision ?? ""
                            onSubmit: accessible => {
                                if (controls.bluetooth.startDiscovery(
                                        controls, adapterRow.bluetoothAdapter.id, targetRevision, accessible)) {
                                    controls.discoveryOpen = true
                                    discoveryBack.forceActiveFocus(Qt.TabFocusReason)
                                }
                            }
                            onActiveFocusChanged: if (activeFocus) adapterRow.reveal()
                        }
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            text: {
                const radio = controls.radio
                if (radio.changing) return qsTr("Changing Bluetooth power…")
                if (radio.error === "denied") return qsTr("Permission denied for Bluetooth power changes.")
                if (radio.error === "changed") return qsTr("Bluetooth adapter changed. Check its state and try again.")
                if (radio.error === "failed") return qsTr("Could not confirm the Bluetooth power change.")
                if (radio.status === "loading") return qsTr("Checking Bluetooth status…")
                if (radio.status === "absent") return qsTr("No Bluetooth adapter")
                return radio.adapterCount ? "" : qsTr("Bluetooth power controls unavailable")
            }
            wrapMode: Text.WordWrap
            color: controls.radio.error ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
            onTextChanged: if (visible && controls.bluetoothOpen && controls.radio.error)
                Accessible.announce(this.text, Accessible.Polite)
        }
        RadioAction {
            id: pairedEntry
            text: qsTr("Paired Devices")
            onSubmit: {
                controls.pairedOpen = true
                pairedBack.forceActiveFocus(Qt.TabFocusReason)
            }
        }
    }
    ColumnLayout {
        id: pairedPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.pairedOpen && !controls.managedOpen
        spacing: theme.tokens.space.sm
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: pairedBack
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Bluetooth adapters")
                onSubmit: {
                    controls.pairedOpen = false
                    pairedEntry.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            Label {
                text: qsTr("Paired devices")
                Accessible.role: Accessible.Heading
                color: theme.tokens.colors.text
                font.bold: true
            }
        }
        Label {
            visible: controls.management.count === 0
            text: controls.radio.status === "loading" ? qsTr("Checking Bluetooth status…")
                : controls.radio.status === "unavailable" ? qsTr("Bluetooth service unavailable")
                : qsTr("No paired devices")
            color: theme.tokens.colors.muted
        }
        ScrollView {
            id: pairedScroll
            visible: controls.management.count > 0
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(pairedRows.implicitHeight, 220,
                Math.max(40, controls.bridge.outputHeight - 200))
            contentWidth: availableWidth
            clip: true
            focusPolicy: Qt.NoFocus
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            Column {
                id: pairedRows
                width: pairedScroll.availableWidth
                spacing: theme.tokens.space.xs
                Repeater {
                    model: controls.bluetooth.pairedDevices
                    ReceiptButton {
                        required property var bluetoothDevice
                        width: pairedRows.width
                        enabled: !controls.management.busy
                        text: bluetoothDevice.connected ? qsTr("%1 (%2) · Connected")
                            .arg(bluetoothDevice.name).arg(bluetoothDevice.adapter_label)
                            : qsTr("%1 (%2) · Disconnected").arg(bluetoothDevice.name).arg(bluetoothDevice.adapter_label)
                        Accessible.name: qsTr("Manage %1").arg(text)
                        targetRevision: bluetoothDevice.token
                        onSubmit: {
                            if (controls.bluetooth.selectPairedDevice(bluetoothDevice.id, bluetoothDevice.token)) {
                                controls.managedOpen = true
                                managedBack.forceActiveFocus(Qt.TabFocusReason)
                            }
                        }
                        onActiveFocusChanged: if (activeFocus) {
                            const flick = pairedScroll.contentItem
                            if (y < flick.contentY) flick.contentY = y
                            else if (y + height > flick.contentY + flick.height) flick.contentY = y + height - flick.height
                        }
                    }
                }
            }
        }
    }
    ColumnLayout {
        id: managedPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.managedOpen
        spacing: theme.tokens.space.sm
        property string forgetToken: ""
        readonly property var target: controls.management.target
        readonly property bool confirming: forgetToken.length > 0 && target.token === forgetToken
        onVisibleChanged: if (!visible) forgetToken = ""
        Connections {
            target: controls.bluetooth
            function onManagementChanged() {
                if (managedPage.forgetToken.length && !managedPage.confirming) {
                    managedPage.forgetToken = ""
                    controls.bluetooth.cancelForget()
                    if (managedPage.visible) managedBack.forceActiveFocus(Qt.TabFocusReason)
                }
                if (managedPage.visible && !managedPage.target.token)
                    managedBack.forceActiveFocus(Qt.TabFocusReason)
            }
        }
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: managedBack
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Paired Devices")
                onSubmit: {
                    controls.bluetooth.clearManagement()
                    controls.managedOpen = false
                    pairedBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            Label {
                Layout.fillWidth: true
                text: managedPage.target.name ?? controls.management.name
                textFormat: Text.PlainText
                elide: Text.ElideRight
                Accessible.role: Accessible.Heading
                color: theme.tokens.colors.text
                font.bold: true
            }
        }
        Label {
            visible: !!managedPage.target.token
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: {
                const target = managedPage.target
                if (!target.token) return ""
                const adapter = target.adapter_name ? qsTr("%1 (%2)").arg(target.adapter_name).arg(target.adapter_label)
                    : target.adapter_label
                if (!target.powered) return qsTr("%1 · Bluetooth off").arg(adapter)
                if (target.blocked) return qsTr("%1 · Blocked").arg(adapter)
                return target.connected ? qsTr("%1 · Connected").arg(adapter) : qsTr("%1 · Disconnected").arg(adapter)
            }
            color: theme.tokens.colors.muted
        }
        RowLayout {
            Layout.fillWidth: true
            visible: !!managedPage.target.token && !managedPage.confirming
            ReceiptButton {
                Layout.fillWidth: true
                readonly property string operation: managedPage.target.connected ? "disconnect" : "connect"
                text: operation === "disconnect" ? qsTr("Disconnect") : qsTr("Connect")
                enabled: !controls.management.busy && managedPage.target.powered === true
                    && (operation === "disconnect" || managedPage.target.blocked === false)
                targetRevision: [controls.radio.revision, managedPage.target.token, operation].join("/")
                onSubmit: accessible => controls.bluetooth.managePairedDevice(
                    controls, operation, managedPage.target.token, controls.radio.revision, accessible)
            }
            ReceiptButton {
                Layout.fillWidth: true
                text: qsTr("Forget Device…")
                enabled: !controls.management.busy
                targetRevision: managedPage.target.token ?? ""
                onSubmit: accessible => {
                    if (controls.bluetooth.prepareForget(
                            controls, managedPage.target.token, controls.radio.revision, accessible)) {
                        managedPage.forgetToken = managedPage.target.token
                        keepDevice.forceActiveFocus(Qt.TabFocusReason)
                    }
                }
            }
        }
        Label {
            visible: managedPage.confirming
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: qsTr("You’ll need to pair this device again before reconnecting.")
            color: theme.tokens.colors.text
        }
        RowLayout {
            visible: managedPage.confirming
            Layout.fillWidth: true
            ReceiptButton {
                id: keepDevice
                Layout.fillWidth: true
                text: qsTr("Keep Device")
                onSubmit: {
                    controls.bluetooth.cancelForget()
                    managedPage.forgetToken = ""
                    managedBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            ReceiptButton {
                Layout.fillWidth: true
                text: qsTr("Forget")
                targetRevision: [controls.radio.revision, managedPage.forgetToken].join("/")
                onSubmit: accessible => {
                    if (!managedPage.confirming) return
                    controls.bluetooth.managePairedDevice(
                        controls, "forget", managedPage.forgetToken, controls.radio.revision, accessible)
                    controls.bluetooth.cancelForget()
                    managedPage.forgetToken = ""
                    managedBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
        }
        Label {
            id: managementStatus
            Layout.fillWidth: true
            visible: text.length > 0
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
            text: {
                switch (controls.management.state) {
                case "working": return qsTr("Updating Bluetooth device…")
                case "connect": return qsTr("Device connected.")
                case "disconnect": return qsTr("Device disconnected.")
                case "forget": return qsTr("Device forgotten.")
                case "denied": return qsTr("Permission denied for this Bluetooth operation.")
                case "failed": return qsTr("Could not confirm the Bluetooth change.")
                case "changed": return qsTr("Bluetooth device unavailable.")
                default: return managedPage.target.token ? "" : qsTr("Bluetooth device unavailable.")
                }
            }
            onTextChanged: if (managedPage.visible && visible) Accessible.announce(managementStatus.text, Accessible.Polite)
        }
    }
    ColumnLayout {
        id: discoveryPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.discoveryOpen && !controls.pairingOpen
        spacing: theme.tokens.space.sm
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: discoveryBack
                text: qsTr("Back")
                Accessible.name: qsTr("Back to Bluetooth adapters")
                onSubmit: {
                    controls.bluetooth.clearDiscovery()
                    controls.discoveryOpen = false
                    bluetoothBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            Label {
                Layout.fillWidth: true
                text: qsTr("Nearby devices")
                color: theme.tokens.colors.text
                font.bold: true
                Accessible.role: Accessible.Heading
            }
            ReceiptButton {
                text: controls.discovery.active ? qsTr("Stop Scan") : qsTr("Scan Again")
                enabled: controls.discovery.active
                    ? controls.discovery.state === "starting" || controls.discovery.state === "scanning"
                    : controls.discovery.retry && !controls.radio.changing
                targetRevision: [controls.radio.revision, controls.discovery.serial, controls.discovery.active].join("/")
                onSubmit: accessible => {
                    if (controls.discovery.active)
                        controls.bluetooth.stopDiscovery(controls, controls.radio.revision, accessible)
                    else controls.bluetooth.startDiscovery(
                        controls, controls.discovery.path, controls.radio.revision, accessible)
                }
            }
        }
        Label {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: {
                switch (controls.discovery.state) {
                case "starting": return qsTr("Starting scan…")
                case "scanning": return qsTr("Looking for nearby devices…")
                case "stopping": return qsTr("Stopping scan…")
                case "changed": return qsTr("Bluetooth adapter unavailable.")
                case "denied": return qsTr("Permission denied for Bluetooth scanning.")
                case "failed": return qsTr("Could not complete the Bluetooth scan.")
                case "finished": return controls.discovery.count ? qsTr("Scan complete.") : qsTr("No devices found.")
                default: return ""
                }
            }
            color: theme.tokens.colors.muted
        }
        ScrollView {
            id: discoveryScroll
            visible: controls.discovery.count > 0
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(deviceResults.implicitHeight, 220,
                Math.max(40, controls.bridge.outputHeight - 200))
            contentWidth: availableWidth
            clip: true
            focusPolicy: Qt.NoFocus
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            Column {
                id: deviceResults
                width: discoveryScroll.availableWidth
                spacing: theme.tokens.space.xs
                Repeater {
                    model: controls.bluetooth.devices
                    RowLayout {
                        id: deviceRow
                        required property var bluetoothDevice
                        width: deviceResults.width
                        readonly property string name: bluetoothDevice.name || bluetoothDevice.address || qsTr("Unnamed device")
                        function reveal() {
                            const flick = discoveryScroll.contentItem
                            if (y < flick.contentY) flick.contentY = y
                            else if (y + height > flick.contentY + flick.height) flick.contentY = y + height - flick.height
                        }
                        Label {
                            Layout.fillWidth: true
                            text: deviceRow.bluetoothDevice.connected ? qsTr("%1 · Connected").arg(deviceRow.name)
                                : deviceRow.bluetoothDevice.paired ? qsTr("%1 · Paired").arg(deviceRow.name) : deviceRow.name
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            Accessible.name: text
                            Accessible.focusable: true
                            activeFocusOnTab: true
                            background: Rectangle {
                                visible: parent.activeFocus
                                radius: theme.tokens.radius.small
                                color: theme.tokens.colors.selection
                                border.color: theme.tokens.colors.focus
                            }
                            onActiveFocusChanged: if (activeFocus) deviceRow.reveal()
                            color: theme.tokens.colors.text
                        }
                        ReceiptButton {
                            visible: deviceRow.bluetoothDevice.pairable
                            enabled: !controls.pairing.busy && !controls.radio.changing
                            text: qsTr("Pair")
                            Accessible.name: qsTr("Pair %1").arg(deviceRow.name)
                            targetRevision: [controls.radio.revision, controls.discovery.serial,
                                deviceRow.bluetoothDevice.id, deviceRow.bluetoothDevice.address,
                                deviceRow.bluetoothDevice.address_type].join("/")
                            onSubmit: accessible => {
                                const device = deviceRow.bluetoothDevice
                                if (controls.bluetooth.startPairing(controls, device.id, device.address,
                                        controls.discovery.serial, controls.radio.revision, accessible)) {
                                    controls.pairingOpen = true
                                    Qt.callLater(pairingPage.focusPrompt)
                                }
                            }
                            onActiveFocusChanged: if (activeFocus) deviceRow.reveal()
                        }
                    }
                }
            }
        }
    }
    ColumnLayout {
        id: pairingPage
        parent: viewport.contentItem
        width: viewport.width
        visible: controls.pairingOpen
        spacing: theme.tokens.space.sm
        readonly property bool entryRequired: controls.pairing.kind === "pin" || controls.pairing.kind === "passkey"
        readonly property int codeLimit: controls.pairing.kind === "pin" ? 16 : 6
        readonly property bool submitAllowed: entryRequired ? enteredCode.length > 0
            : controls.pairing.kind === "confirm" || controls.pairing.kind === "authorize"
        property string enteredCode: ""
        property string previousPrompt: ""
        onVisibleChanged: if (!visible) enteredCode = ""

        function focusPrompt() {
            if (!visible) return
            const prompt = [controls.pairing.serial, controls.pairing.challenge, controls.pairing.state].join("/")
            if (prompt === previousPrompt) return
            previousPrompt = prompt
            enteredCode = ""
            if (entryRequired) pinField.forceActiveFocus(Qt.TabFocusReason)
            else pairClose.forceActiveFocus(Qt.TabFocusReason)
        }
        function submit(accessible) {
            controls.bluetooth.respondPairing(controls, controls.radio.revision, controls.pairing.serial,
                controls.pairing.challenge, entryRequired ? enteredCode : "", accessible)
        }
        function editCode(event) {
            let first = pinField.selectionStart
            let last = pinField.selectionEnd
            let replacement = ""
            if (event.key === Qt.Key_Backspace) {
                if (first === last) first = Math.max(0, first - 1)
            } else if (event.key === Qt.Key_Delete) {
                if (first === last) last = Math.min(enteredCode.length, last + 1)
            } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                if (submitAllowed) submit(false)
                event.accepted = true
                return
            } else {
                const allowed = controls.pairing.kind === "pin" ? /^[ -~]+$/ : /^[0-9]+$/
                if ((event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))
                        || !allowed.test(event.text)) return
                replacement = event.text
            }
            const next = enteredCode.slice(0, first) + replacement + enteredCode.slice(last)
            if (next.length <= codeLimit) {
                enteredCode = next
                pinField.cursorPosition = first + replacement.length
            }
            event.accepted = true
        }
        Connections {
            target: controls.bluetooth
            function onPairChanged() { Qt.callLater(pairingPage.focusPrompt) }
        }
        Label {
            text: qsTr("Pair Bluetooth device")
            color: theme.tokens.colors.text
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Label {
            Layout.fillWidth: true
            text: controls.pairing.name ?? ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: theme.tokens.colors.text
        }
        Label {
            id: pairingInstructions
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: {
                switch (controls.pairing.kind) {
                case "confirm": return qsTr("Confirm that this code matches the one on the device.")
                case "authorize": return qsTr("Allow pairing with this Bluetooth device?")
                case "pin": return qsTr("Enter the PIN from the device.")
                case "passkey": return qsTr("Enter the numeric passkey from the device.")
                case "display-pin":
                case "display-passkey": return qsTr("Enter this code on the Bluetooth device.")
                }
                switch (controls.pairing.state) {
                case "preparing": return qsTr("Preparing pairing…")
                case "paired": return qsTr("Device paired.")
                case "canceled": return qsTr("Pairing canceled.")
                case "rejected": return qsTr("Pairing rejected.")
                case "timeout": return qsTr("Pairing timed out.")
                case "changed": return qsTr("Bluetooth device unavailable.")
                case "failed": return qsTr("Could not confirm pairing.")
                default: return qsTr("Pairing…")
                }
            }
            color: theme.tokens.colors.muted
        }
        Label {
            visible: text.length > 0
            text: controls.pairing.code ?? ""
            textFormat: Text.PlainText
            font.bold: true
            font.pixelSize: theme.tokens.font.subtitle
            color: theme.tokens.colors.text
        }
        Label {
            visible: controls.pairing.kind === "display-passkey"
            text: qsTr("%1 of 6 digits entered").arg(controls.pairing.entered ?? 0)
            color: theme.tokens.colors.muted
        }
        TextField {
            id: pinField
            visible: pairingPage.entryRequired
            Layout.fillWidth: true
            placeholderText: controls.pairing.kind === "pin" ? qsTr("Bluetooth PIN") : qsTr("Bluetooth passkey")
            Accessible.description: placeholderText
            Accessible.labelledBy: pairingInstructions
            Accessible.role: Accessible.EditableText
            Accessible.passwordEdit: true
            // Qt reports raw TextChanged contents for password edits. The
            // accessible control must only hold the rendered mask.
            readOnly: true
            selectByMouse: true
            text: "•".repeat(pairingPage.enteredCode.length)
            Keys.onPressed: event => pairingPage.editCode(event)
        }
        RowLayout {
            Layout.fillWidth: true
            ReceiptButton {
                id: pairClose
                text: controls.pairing.busy ? qsTr("Cancel Pairing") : qsTr("Done")
                targetRevision: [controls.radio.revision, controls.pairing.serial, controls.pairing.busy].join("/")
                onSubmit: accessible => {
                    if (controls.pairing.busy)
                        controls.bluetooth.cancelPairing(controls, controls.radio.revision, controls.pairing.serial, accessible)
                    else {
                        controls.bluetooth.clearPairing()
                        controls.pairingOpen = false
                        discoveryBack.forceActiveFocus(Qt.TabFocusReason)
                    }
                }
            }
            Item { Layout.fillWidth: true }
            ReceiptButton {
                visible: pairingPage.entryRequired || controls.pairing.kind === "confirm"
                    || controls.pairing.kind === "authorize"
                enabled: pairingPage.submitAllowed
                text: pairingPage.entryRequired ? qsTr("Submit Code") : qsTr("Confirm Pairing")
                targetRevision: [controls.radio.revision, controls.pairing.serial, controls.pairing.challenge].join("/")
                onSubmit: accessible => pairingPage.submit(accessible)
            }
        }
    }
    component TileSurface: Rectangle {
        id: tile
        readonly property color surface: theme.tokens.colors.surface
        // A single status row wraps the circular symbol with an even inset.
        // Expanded groups keep the corners clear of secondary controls.
        radius: theme.highContrast ? theme.tokens.radius.large
            : height <= 52 ? height / 2 : theme.tokens.radius.window
        readonly property bool dark: theme.scheme === "dark"
        color: theme.highContrast ? surface : "transparent"
        border.width: theme.highContrast ? 1 : 0
        border.color: theme.tokens.colors.border
        // The software renderer clips Rectangle gradients in whole pixels.
        // Paint the fill and the highlight along the same antialiased path.
        Canvas {
            anchors.fill: parent
            visible: !theme.highContrast
            antialiasing: true
            readonly property bool dark: tile.dark
            readonly property real corner: tile.radius
            onDarkChanged: requestPaint()
            onCornerChanged: requestPaint()
            onVisibleChanged: if (visible) requestPaint()
            onWidthChanged: requestPaint()
            onHeightChanged: requestPaint()
            onPaint: {
                const p = getContext("2d")
                p.reset()
                const r = Math.min(corner, width / 2, height / 2) - 0.5
                if (r <= 0) return
                const glass = p.createLinearGradient(0, 0, 0, height)
                glass.addColorStop(0, dark ? "#a4545864" : Qt.alpha(tile.surface, 0.87))
                glass.addColorStop(0.32, dark ? "#a43a3d47" : Qt.alpha(tile.surface, 0.72))
                glass.addColorStop(1, Qt.alpha(tile.surface, 0.53))
                p.beginPath()
                p.roundedRect(0.5, 0.5, width - 1, height - 1, r, r)
                p.fillStyle = glass
                p.fill()
                p.strokeStyle = dark ? "#30ffffff" : "#88ffffff"
                p.stroke()
            }
        }
    }

    component TileDisclosure: ReceiptButton {
        id: tileButton
        horizontalPadding: 10
        anchors.fill: parent
        z: 1
        hoverEnabled: true
        background: Rectangle {
            radius: tileButton.parent.radius
            color: controls.rowFeedback(tileButton)
            border.width: tileButton.visualFocus ? 2 : 0
            border.color: theme.tokens.colors.focus
        }
        contentItem: Item {
            ControlGlyph {
                glyph: "disclosure"
                ink: theme.tokens.colors.muted
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
            }
        }
    }

    component ControlGroup: TileSurface {
        id: group
        property bool paired: false
        Layout.columnSpan: paired ? 1 : controlPage.columns
        Layout.preferredWidth: paired ? 160 : -1
        Layout.fillHeight: paired
        default property alias items: column.data
        readonly property int inset: controls.width < 330 ? 6 : 10
        Layout.fillWidth: true
        implicitHeight: column.implicitHeight + 2 * inset
        property Item contents: ColumnLayout {
            id: column
            parent: group
            x: group.inset
            y: group.inset
            width: group.width - 2 * group.inset
            spacing: theme.tokens.space.xs
        }
    }

    component ControlGlyph: Shapes.Shape {
        id: mark
        required property string glyph
        required property color ink
        property int waves: 0
        width: 18
        height: 18
        Accessible.ignored: true
        Shapes.ShapePath {
            strokeWidth: 1.5
            strokeColor: mark.ink
            fillColor: "transparent"
            capStyle: Shapes.ShapePath.RoundCap
            joinStyle: Shapes.ShapePath.RoundJoin
            PathSvg {
                path: {
                    switch (mark.glyph) {
                    case "muted": return "M11 5L16 13M16 5L11 13"
                    case "sound":
                        let arcs = ""
                        for (let i = 0; i < mark.waves; ++i) {
                            const h = 2 + i * 2
                            arcs += "M" + (10.5 + i * 1.9) + " " + (9-h) + "q" + (h*0.85) + " " + h + " 0 " + (2*h)
                        }
                        return arcs
                    case "display": return "M4 3H14Q16 3 16 5V11Q16 13 14 13H4Q2 13 2 11V5Q2 3 4 3ZM9 13V15M6 15H12"
                    case "power": return "M10 2L4 10H8L7 16L14 8H10Z"
                    case "network": return "M2 9A7 7 0 1 0 16 9A7 7 0 1 0 2 9H16M9 2C5 5 5 13 9 16C13 13 13 5 9 2Z"
                    case "bluetooth": return "M4 5L13 13L9 16V2L13 5L4 13"
                    case "clipboard": return "M6 3.5H3V16H15V3.5H12M7 1.5H11Q12 1.5 12 3V4Q12 5.5 11 5.5H7Q6 5.5 6 4V3Q6 1.5 7 1.5ZM6 9H12M6 12H10"
                    case "checked": return "M3.5 9L7.5 13L14.5 5"
                    case "disclosure": return "M7 5L11 9L7 13"
                    default: return ""
                    }
                }
            }
        }
        Shapes.ShapePath {
            strokeWidth: -1
            fillColor: mark.ink
            PathSvg {
                path: mark.glyph === "sound" || mark.glyph === "muted" ? "M1 6.5H4L8 3V15L4 11.5H1Z" : ""
            }
        }
    }

    component StatusSymbol: Rectangle {
        id: symbol
        required property string kind
        property int waves: 2
        property bool alongside: false
        Layout.rowSpan: alongside ? 2 : 1
        implicitWidth: alongside ? 32 : 26
        implicitHeight: implicitWidth
        radius: height / 2
        property bool activeStatus: true
        property bool warning: false
        property color ink: !activeStatus ? (theme.highContrast ? theme.tokens.colors.surface : theme.tokens.colors.text)
            : theme.highContrast ? theme.tokens.colors.onAccent : "white"
        Rectangle {
            anchors.fill: parent
            radius: parent.radius
            visible: !theme.highContrast
            gradient: Gradient {
                GradientStop { position: 0; color: "#36ffffff" }
                GradientStop { position: 0.20; color: "#00ffffff" }
                GradientStop { position: 0.80; color: "#00000000" }
                GradientStop { position: 1; color: "#20000000" }
            }
        }
        color: !activeStatus ? theme.tokens.colors.border
            : theme.highContrast ? theme.tokens.colors.accent
            : warning ? "#c33232" : kind === "power" ? "#158457"
            : kind === "network" || kind === "bluetooth" ? "#1675dd"
            : kind === "display" ? "#8254bf" : "#526377"
        Accessible.ignored: true
        ControlGlyph {
            anchors.centerIn: parent
            scale: symbol.alongside ? 1.12 : 1
            ink: symbol.ink
            glyph: symbol.kind
            waves: symbol.waves
        }
    }

    GridLayout {
        id: controlPage
        columns: pairDisplay || pairRadios ? 2 : 1
        columnSpacing: theme.tokens.space.sm
        rowSpacing: theme.tokens.space.sm
        readonly property bool tiles: width >= 336 && !theme.highContrast
        readonly property bool pairDisplay: tiles && controls.bridge.panelDisplays.length === 1
            && !controls.mode.active && !controls.mode.configured
        readonly property bool pairRadios: tiles && !controls.wifi.available
            && !controls.connection.name && !bluetoothButton.visible && !controls.radio.count
        parent: viewport.contentItem
        width: viewport.width
        visible: !controls.powerOpen && !controls.clipboardOpen && !controls.bluetoothOpen && !controls.networksOpen
            && !controls.savedNetworksOpen
        GridLayout {
            Layout.columnSpan: controlPage.columns
            Layout.fillWidth: true
            columns: width >= controlTitle.implicitWidth + modePicker.implicitWidth + columnSpacing ? 2 : 1
            rowSpacing: theme.tokens.space.xs
            Label {
                id: controlTitle
                Layout.fillWidth: true
                text: qsTr("Control Center")
                color: theme.tokens.colors.text
                font.pixelSize: theme.tokens.font.subtitle
                font.bold: true
                elide: Text.ElideRight
                Accessible.role: Accessible.Heading
            }
            Rectangle {
                id: modePicker
                Layout.fillWidth: parent.columns === 1
                implicitWidth: 106
                implicitHeight: 30
                radius: 15
                color: theme.scheme === "dark" ? "#44000000" : "#140b1730"
                border.width: theme.highContrast ? 1 : 0
                border.color: theme.tokens.colors.border
                Row {
                    anchors.centerIn: parent
                    width: parent.width - 4
                    Repeater {
                        id: modes
                        model: ["light", "dark", "auto"]
                        delegate: CheckBox {
                            id: option
                            required property string modelData
                            // Reflect only saved changes, including on first open and after failed writes.
                            checked: theme.mode === modelData
                            nextCheckState: function() { return checkState }
                            indicator: null
                            width: parent.width / modes.count
                            height: 26
                            padding: 0
                            hoverEnabled: true
                            text: modelData === "light" ? qsTr("Light appearance")
                                : modelData === "dark" ? qsTr("Dark appearance") : qsTr("Automatic appearance")
                            Accessible.name: text
                            Accessible.role: Accessible.RadioButton
                            property bool hintAllowed: false
                            onHoveredChanged: hintAllowed = hovered
                            onDownChanged: if (down) hintAllowed = false
                            Luma.WindowHint {
                                appearance: theme
                                visible: controls.opened && option.hovered && option.hintAllowed
                                text: option.text
                            }
                            required property int index
                            function selectMode() {
                                hintAllowed = false
                                appearanceError.visible = !theme.choose(modelData)
                            }
                            function move(step) {
                                const target = modes.itemAt((index + step + modes.count) % modes.count)
                                target.forceActiveFocus(Qt.TabFocusReason)
                                target.selectMode()
                            }
                            Keys.onLeftPressed: move(-1)
                            Keys.onRightPressed: move(1)
                            onClicked: {
                                if (!contains(Qt.point(pressX, pressY))) return
                                if (!activeFocus) forceActiveFocus(Qt.MouseFocusReason)
                                selectMode()
                            }
                            background: Rectangle {
                                radius: height / 2
                                color: {
                                    const colors = theme.tokens.colors
                                    if (option.down) return option.checked ? colors.accentPressed : colors.selection
                                    if (!option.checked) return option.hovered ? colors.surface : "transparent"
                                    return option.hovered ? Qt.tint(colors.accent, Qt.alpha(colors.onAccent, 0.1))
                                        : colors.accent
                                }
                                border.width: option.visualFocus ? 2 : 0
                                border.color: option.checked ? theme.tokens.colors.onAccent : theme.tokens.colors.focus
                            }
                            contentItem: Item {
                                Shapes.Shape {
                                    anchors.centerIn: parent
                                    width: 18
                                    height: 18
                                    Shapes.ShapePath {
                                        readonly property color ink: option.checked
                                            ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                        strokeColor: ink
                                        strokeWidth: 1.5
                                        capStyle: Shapes.ShapePath.RoundCap
                                        joinStyle: Shapes.ShapePath.RoundJoin
                                        fillColor: option.modelData === "auto" ? ink : "transparent"
                                        PathSvg {
                                            path: option.modelData === "light"
                                                ? "M13 9a4 4 0 1 1-8 0a4 4 0 1 1 8 0 M9 1v1.5 M9 15.5V17 M1 9h1.5 M15.5 9H17 M3.3 3.3l1.1 1.1 M13.6 13.6l1.1 1.1 M3.3 14.7l1.1-1.1 M13.6 4.4l1.1-1.1"
                                                : option.modelData === "dark"
                                                ? "M7 2A7.2 7.2 0 1 0 16 11A7.3 7.3 0 0 1 7 2Z"
                                                : "M9 2a7 7 0 1 0 0 14a7 7 0 1 0 0-14Z M9 2v14a7 7 0 0 0 0-14Z"
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        // Keep failures beside either focused control when the header wraps.
        Label {
            id: appearanceError
            Layout.columnSpan: controlPage.columns
            Layout.fillWidth: true
            visible: false
            text: qsTr("Couldn’t save appearance. Try again.")
            color: theme.tokens.colors.error
            wrapMode: Text.Wrap
            Accessible.role: Accessible.AlertMessage
        }
        RadioAction {
            id: motionToggle
            Layout.columnSpan: controlPage.columns
            text: qsTr("Reduce motion")
            radioSwitch: true
            checked: theme.reduceMotion
            targetRevision: checked ? "reduced" : "standard"
            Accessible.role: Accessible.CheckBox
            Accessible.checkable: true
            Accessible.checked: checked
            onSubmit: appearanceError.visible = !theme.chooseReducedMotion(!checked)
        }
        ReceiptButton {
            id: stopSharingButton
            Layout.columnSpan: controlPage.columns
            visible: targetRevision.length > 0
            Layout.fillWidth: true
            text: qsTr("Stop sharing")
            Accessible.name: qsTr("Stop screen sharing")
            Accessible.description: controls.bridge.shortcutLabels.stop_sharing
            targetRevision: controls.bridge.screenSharingGeneration
            onSubmit: {
                if (!visible || !controls.opened || !controls.bridge.windowMenuFocused(controls)) return
                controls.bridge.stopScreenSharing(targetRevision)
                controls.close()
            }
        }
        ReceiptButton {
            Layout.columnSpan: controlPage.columns
            id: lockButton
            visible: controls.bridge.sessionLockAvailable
            enabled: !controls.lockRequest.length
            Layout.fillWidth: true
            text: qsTr("Lock Screen")
            Accessible.description: controls.bridge.shortcutLabels.lock_session
            onDoubleClicked: { opening = ""; pressReceipt = "" }
            onSubmit: (accessible, press) => {
                controls.lockRequest = controls.bridge.requestSessionLock(controls, lockButton, press, accessible)
                controls.lockRejected = !controls.lockRequest.length
            }
        }
        Label {
            Layout.columnSpan: controlPage.columns
            Layout.fillWidth: true
            visible: controls.lockRejected
            text: qsTr("Couldn’t lock the screen. Try again.")
            color: theme.tokens.colors.errorStrong
            wrapMode: Text.WordWrap
            onVisibleChanged: if (visible) Accessible.announce(text, Accessible.Polite)
        }
        ControlGroup {
            GridLayout {
                columns: 3
                Layout.fillWidth: true
                columnSpacing: 8
                rowSpacing: 6
                // Keep the slider controls first in the keyboard focus order.
                GridLayout {
                    id: audioHeading
                    Layout.row: 0
                    Layout.column: controls.sound.available ? 1 : 0
                    Layout.columnSpan: 3 - Layout.column - (outputPicker.visible ? 1 : 0)
                    readonly property bool compact: controlPage.tiles && !controls.sound.available
                    columns: compact || controls.sound.available ? 2 : 3
                    columnSpacing: compact ? 7 : 5
                    rowSpacing: compact ? 1 : theme.tokens.space.xs
                    Layout.fillWidth: true
                    StatusSymbol { visible: !controls.sound.available; kind: "sound"; alongside: audioHeading.compact; activeStatus: controls.sound.available }
                    Label {
                        id: soundTitle
                        text: qsTr("Sound output")
                        color: theme.tokens.colors.text
                        font.bold: true
                        Accessible.role: Accessible.Heading
                    }
                    Label {
                        visible: controls.sound.available
                        Layout.fillWidth: true
                        horizontalAlignment: Text.AlignRight
                        readonly property int percent: Math.round(volumeSlider.position * 100)
                        text: qsTr("%1%").arg(percent)
                        Accessible.name: qsTr("Output volume %1 percent").arg(percent)
                        color: theme.tokens.colors.muted
                    }
                    Label {
                        Layout.fillWidth: true
                        Layout.columnSpan: audioHeading.columns - (audioHeading.compact ? 1 : 0)
                        readonly property string details: controls.sound.available ? controls.sound.name : !controls.sound.configured
                            ? qsTr("Audio service is not configured for this session")
                            : controls.sound.loading ? qsTr("Checking audio outputs…")
                            : controls.sound.error === "unavailable" ? qsTr("Audio service unavailable") : qsTr("No audio output")
                        readonly property bool remoteAudioOff: controls.bridge.remoteSession && !controls.sound.configured
                        Accessible.name: details
                        Accessible.description: remoteAudioOff ? text : ""
                        text: remoteAudioOff ? qsTr("Off. See System Settings → Sound for setup.")
                            : audioHeading.compact && !controls.sound.configured ? qsTr("Not configured") : details
                        textFormat: Text.PlainText
                        font.pixelSize: audioHeading.compact || controls.sound.available ? theme.tokens.font.small : theme.tokens.font.body
                        wrapMode: Text.WordWrap
                        color: theme.tokens.colors.muted
                    }
                }
                RowLayout {
                    Layout.row: 1
                    Layout.column: 0
                    Layout.columnSpan: 3
                    visible: controls.sound.available
                    Layout.fillWidth: true
                    VolumeStep {
                        id: volumeDown
                        operation: "down"
                        Accessible.name: qsTr("Decrease volume")
                        enabled: controls.sound.volume > 0
                    }
                    AudioSlider { id: volumeSlider }
                    VolumeStep {
                        operation: "up"
                        Accessible.name: qsTr("Increase volume")
                        enabled: controls.sound.volume < 100
                    }
                }
                SoundToggle {
                    text: controls.sound.muted ? qsTr("Unmute") : qsTr("Mute")
                    operation: "mute"
                    visible: controls.sound.available
                    Layout.row: 0
                    Layout.column: 0
                    Layout.preferredWidth: 32
                    Layout.preferredHeight: 32
                    padding: 0
                    Accessible.name: text
                    contentItem: StatusSymbol {
                        kind: controls.sound.muted ? "muted" : "sound"
                        waves: Math.ceil(volumeSlider.position * 3)
                        color: controls.sound.muted ? theme.tokens.colors.accent : "transparent"
                        ink: controls.sound.muted ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                    }
                }
                SoundToggle {
                    id: outputPicker
                    Layout.row: 0
                    Layout.column: 2
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    visible: controls.sound.count > 0
                    padding: 0
                    text: controls.devicesExpanded ? qsTr("Hide output devices") : qsTr("Show output devices")
                    Accessible.name: text
                    operation: "devices"
                    contentItem: Item {
                        ControlGlyph {
                            anchors.centerIn: parent
                            glyph: "disclosure"
                            rotation: controls.devicesExpanded ? -90 : 90
                            ink: theme.tokens.colors.text
                        }
                    }
                }
            }
            Flickable {
                id: deviceScroll
                readonly property int listHeightLimit: 128
                visible: controls.devicesExpanded && controls.sound.count > 0
                Layout.fillWidth: true
                // If the device list would fill the entire popup, scroll it with
                // the page so the wheel can always reach the surrounding controls.
                Layout.preferredHeight: controls.heightLimit - controls.topPadding - controls.bottomPadding <= listHeightLimit
                    ? deviceRows.implicitHeight : Math.min(listHeightLimit, deviceRows.implicitHeight)
                contentWidth: width
                contentHeight: deviceRows.implicitHeight
                clip: true
                interactive: contentHeight > height
                acceptedButtons: Qt.NoButton
                boundsBehavior: Flickable.StopAtBounds
                flickableDirection: Flickable.VerticalFlick
                ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }
                onHeightChanged: Qt.callLater(controls.revealFocusedControl)
                onContentHeightChanged: Qt.callLater(controls.revealFocusedControl)
                onInteractiveChanged: Qt.callLater(controls.revealFocusedControl)
                Column {
                    id: deviceRows
                    width: deviceScroll.width
                    spacing: theme.tokens.space.xs
                    Repeater {
                        model: controls.audio.outputs
                        SoundButton {
                            id: device
                            required property var audioDevice
                            width: deviceRows.width
                            operation: "select"
                            deviceIndex: audioDevice.target
                            readonly property bool current: controls.sound.selected === deviceIndex
                            text: audioDevice.name
                            leftPadding: 26
                            rightPadding: 14
                            contentItem: Label {
                                text: device.text
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                verticalAlignment: Text.AlignVCenter
                                font.bold: device.current
                                color: theme.tokens.colors.text
                            }
                            ControlGlyph {
                                visible: device.current
                                anchors.left: parent.left
                                anchors.leftMargin: 5
                                anchors.verticalCenter: parent.verticalCenter
                                glyph: "checked"
                                ink: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.accent
                            }
                            checked: current
                            Accessible.role: Accessible.RadioButton
                            Accessible.name: audioDevice.name
                            Accessible.checkable: true
                        }
                    }
                }
            }
            Label {
                id: audioStatus
                Layout.fillWidth: true
                visible: text.length > 0
                text: controls.sound.changing ? qsTr("Updating audio…")
                    : controls.sound.error === "changed" ? qsTr("Audio output changed. Check its state and try again.")
                    : controls.sound.error === "write_failed" ? qsTr("Could not change audio. Try again.") : ""
                color: controls.sound.changing ? theme.tokens.colors.muted : theme.tokens.colors.errorStrong
                wrapMode: Text.WordWrap
                onTextChanged: if (audioStatus.text.length && controls.opened && !controls.sound.changing)
                    Accessible.announce(audioStatus.text, Accessible.Polite)
            }
        }
        ControlGroup {
            id: displayGroup
            property Item disclosure: SettingsLaunchButton {
                id: displayButton
                parent: displayGroup
                anchors.fill: parent
                z: 1
                appearance: theme
                bridge: controls.bridge
                popup: controls
                launchDesktopAction: "OpenDisplays"
                horizontalPadding: 10
                visible: available
                text: qsTr("Open Display Settings")
                Accessible.name: text
                background: Rectangle {
                    radius: displayGroup.radius
                    color: controls.rowFeedback(displayButton)
                    border.width: displayButton.visualFocus ? 2 : 0
                    border.color: theme.tokens.colors.focus
                }
                contentItem: Item {
                    ControlGlyph {
                        glyph: "disclosure"
                        ink: theme.tokens.colors.muted
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }
                onRejected: controls.displayRejected = true
            }
            paired: controlPage.pairDisplay
            GridLayout {
                Layout.rightMargin: displayButton.visible ? 16 : 0
                columns: 2
                columnSpacing: 7
                rowSpacing: 1
                Layout.fillWidth: true
                StatusSymbol { kind: "display"; alongside: controlPage.pairDisplay }
                Label {
                    id: displayTitle
                    text: qsTr("Displays")
                    Layout.fillWidth: true
                    color: theme.tokens.colors.text
                    font.bold: true
                    Accessible.role: Accessible.Heading
                }
                Repeater {
                    model: controls.bridge.panelDisplays
                    Label {
                        Layout.columnSpan: controlPage.pairDisplay ? 1 : 2
                        Layout.minimumWidth: 0
                        font.pixelSize: controlPage.pairDisplay ? theme.tokens.font.small : theme.tokens.font.body
                        required property int index
                        required property var modelData
                        Layout.fillWidth: true
                        readonly property string details: qsTr("Display %1 · %2 × %3 · %4×")
                            .arg(index + 1).arg(modelData.width).arg(modelData.height).arg(modelData.scale)
                        Accessible.name: details
                        text: controlPage.pairDisplay ? qsTr("%1 × %2 · %3×")
                            .arg(modelData.width).arg(modelData.height).arg(modelData.scale) : details
                        color: theme.tokens.colors.muted
                        wrapMode: Text.WordWrap
                    }
                }
            }
            Label {
                Layout.fillWidth: true
                Layout.rightMargin: displayButton.visible ? 16 : 0
                visible: controls.displayRejected || (!displayButton.available && controls.bridge.directory.ready)
                text: !controls.bridge.remoteSession ? qsTr("Open Displays in System Settings.")
                    : controls.bridge.headlessPreview
                        ? qsTr("To resize, choose “Desktop %1×%2” in the viewer toolbar.")
                            .arg(controls.bridge.outputWidth).arg(controls.bridge.outputHeight)
                        : qsTr("To resize, choose “Desktop size” in the viewer toolbar.")
                wrapMode: Text.Wrap
                color: theme.tokens.colors.muted
                onVisibleChanged: if (visible && controls.opened) Accessible.announce(text, Accessible.Polite)
            }
        }
        ControlGroup {
            paired: controlPage.pairDisplay
            GridLayout {
                columns: controlPage.pairDisplay ? 2 : 3
                columnSpacing: columns === 2 ? 7 : 5
                rowSpacing: 1
                StatusSymbol {
                    alongside: controlPage.pairDisplay
                    kind: "power"
                    activeStatus: controls.supply.status === "ready"
                    warning: controls.supply.warning >= 3
                }
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: controlPage.pairDisplay
                    id: powerTitle
                    text: qsTr("Power")
                    color: theme.tokens.colors.text
                    font.bold: true
                    Accessible.role: Accessible.Heading
                }
                Luma.PowerStatusLabel {
                    id: powerReadout
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    font.pixelSize: parent.columns === 2 ? theme.tokens.font.small : theme.tokens.font.body
                    horizontalAlignment: parent.columns === 2 ? Text.AlignLeft : Text.AlignRight
                    compact: controlPage.pairDisplay
                    supply: controls.supply
                    color: controls.supply.warning >= 3 ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
                    readonly property bool localHint: controls.bridge.remoteSession
                        && (supply.status === "unavailable" || supply.status === "absent")
                    Accessible.description: localHint ? qsTr("Check the battery on your local device.") : ""
                    Binding on text {
                        when: powerReadout.localHint
                        value: (powerReadout.supply.status === "absent" ? powerReadout.details + " · " : "")
                            + qsTr("Check locally")
                    }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                visible: controls.mode.active.length > 0 && controls.mode.writable
                Repeater {
                    model: ["power-saver", "balanced", "performance"]
                    ReceiptButton {
                        required property string modelData
                        visible: controls.mode.offered.indexOf(modelData) >= 0
                        Layout.fillWidth: true
                        text: controls.profileName(modelData)
                        checkable: false
                        checked: controls.mode.active === modelData
                        enabled: modelData !== "performance" || !controls.mode.inhibited
                        targetRevision: controls.mode.revision
                        Accessible.role: Accessible.RadioButton
                        Accessible.checkable: true
                        onSubmit: accessible => controls.profiles.select(controls, modelData, targetRevision, accessible)
                    }
                }
            }
            Label {
                visible: controls.mode.active.length > 0 && !controls.mode.writable
                Layout.fillWidth: true
                text: qsTr("Power mode · %1").arg(controls.profileName(controls.mode.active))
                color: theme.tokens.colors.muted
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: {
                    const mode = controls.mode
                    if (mode.changing) return qsTr("Changing power mode…")
                    if (mode.error === "changed") return qsTr("Power mode changed. Check its state and try again.")
                    if (mode.error === "denied") return qsTr("Permission denied for power mode changes.")
                    if (mode.error === "failed") return qsTr("Could not confirm the power mode change.")
                    if (mode.configured && !mode.active) return qsTr("Power modes unavailable")
                    if (mode.active === "performance" && mode.degraded) return qsTr("Performance is limited")
                    return ""
                }
                color: controls.mode.error ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
                wrapMode: Text.WordWrap
                onTextChanged: if (controls.opened && controls.mode.error) Accessible.announce(text, Accessible.Polite)
            }
        }
        ControlGroup {
            id: networkGroup
            function showSavedNetworks() {
                controls.savedNetworksOpen = true
                controls.network.networks.watchSaved(true)
                savedNetworksBack.forceActiveFocus(Qt.TabFocusReason)
            }
            // Only the summary tile has a single destination. Keep the radio
            // and saved networks as separate targets when Wi-Fi is available.
            property Item disclosure: TileDisclosure {
                id: networkTile
                parent: networkGroup
                visible: networkGroup.paired && controls.network.canManageSavedWifi
                Accessible.name: qsTr("Saved Wi-Fi Networks…")
                onSubmit: networkGroup.showSavedNetworks()
            }
            paired: controlPage.pairRadios
            GridLayout {
                Layout.rightMargin: networkTile.visible ? 16 : 0
                columns: controlPage.pairRadios ? 2 : 3
                columnSpacing: columns === 2 ? 7 : 5
                rowSpacing: 1
                StatusSymbol {
                    alongside: controlPage.pairRadios
                    kind: "network"
                    activeStatus: ["connected", "internet", "local", "limited", "portal"].includes(controls.connection.status)
                }
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: controlPage.pairRadios
                    id: networkTitle
                    text: qsTr("Network")
                    color: theme.tokens.colors.text
                    font.bold: true
                    Accessible.role: Accessible.Heading
                }
                Label {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    font.pixelSize: parent.columns === 2 ? theme.tokens.font.small : theme.tokens.font.body
                    horizontalAlignment: parent.columns === 2 ? Text.AlignLeft : Text.AlignRight
                    wrapMode: Text.WordWrap
                    text: {
                        const summaries = {
                            loading: qsTr("Checking network status…"),
                            unavailable: qsTr("Network service unavailable"),
                            off: qsTr("Networking off"),
                            suspended: qsTr("Networking suspended"),
                            offline: qsTr("Disconnected"),
                            disconnecting: qsTr("Disconnecting…"),
                            connecting: qsTr("Connecting…"),
                            local: qsTr("Local connection"),
                            limited: qsTr("Limited connection"),
                            portal: qsTr("Network sign-in required"),
                            connected: qsTr("Connected"),
                            internet: qsTr("Internet available"),
                        }
                        return summaries[controls.connection.status] ?? qsTr("Network status unknown")
                    }
                    color: theme.tokens.colors.muted
                }
            }
            Label {
                visible: text.length > 0
                Layout.fillWidth: true
                elide: Text.ElideRight
                textFormat: Text.PlainText
                text: {
                    const connection = controls.connection
                    if (!connection.name) return ""
                    const kinds = {ethernet: qsTr("Ethernet"), wifi: qsTr("Wi-Fi"),
                        bluetooth: qsTr("Bluetooth"), mobile: qsTr("Mobile broadband"), vpn: qsTr("VPN")}
                    const kind = kinds[connection.kind]
                    return kind ? qsTr("%1 · %2").arg(kind).arg(connection.name) : connection.name
                }
                color: theme.tokens.colors.text
            }
            RadioAction {
                radioSwitch: true
                visible: controls.wifi.available
                text: checked ? qsTr("Wi-Fi · On") : qsTr("Wi-Fi · Off")
                checked: controls.wifi.enabled
                enabled: controls.wifi.writable && controls.wifi.hardwareEnabled && !controls.wifi.changing
                targetRevision: controls.wifi.revision
                Accessible.name: qsTr("Wi-Fi")
                Accessible.role: Accessible.CheckBox
                Accessible.checkable: true
                Accessible.checked: checked
                onSubmit: accessible => controls.network.toggleWifi(controls, targetRevision, accessible)
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: {
                    const wifi = controls.wifi
                    if (wifi.changing) return qsTr("Changing Wi-Fi…")
                    if (wifi.error === "changed") return qsTr("Wi-Fi changed. Check its state and try again.")
                    if (wifi.error === "denied") return qsTr("Permission denied for Wi-Fi changes.")
                    if (wifi.error === "failed") return qsTr("Could not confirm the Wi-Fi change.")
                    if (wifi.available && !wifi.hardwareEnabled) return qsTr("Wi-Fi hardware switch is off")
                    return ""
                }
                color: controls.wifi.error ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
                wrapMode: Text.WordWrap
                onTextChanged: if (controls.opened && controls.wifi.error) Accessible.announce(this.text, Accessible.Polite)
            }
            RadioAction {
                id: networksEntry
                visible: controls.wifi.available && controls.wifi.enabled && controls.wifi.hardwareEnabled
                text: qsTr("Wi-Fi Networks…")
                onSubmit: controls.showNetworks()
            }
            RadioAction {
                id: savedNetworksEntry
                visible: !networkGroup.paired && controls.network.canManageSavedWifi
                text: qsTr("Saved Wi-Fi Networks…")
                Accessible.name: text
                onSubmit: networkGroup.showSavedNetworks()
            }
        }
        ControlGroup {
            id: bluetoothGroup
            property Item disclosure: TileDisclosure {
                id: bluetoothButton
                parent: bluetoothGroup
                visible: controls.radio.writable === true && controls.radio.adapterCount > 0
                Accessible.name: qsTr("Bluetooth adapters")
                onSubmit: {
                    controls.bluetoothOpen = true
                    bluetoothBack.forceActiveFocus(Qt.TabFocusReason)
                }
            }
            paired: controlPage.pairRadios
            GridLayout {
                Layout.rightMargin: bluetoothButton.visible ? 18 : 0
                columns: controlPage.pairRadios ? 2 : 3
                columnSpacing: columns === 2 ? 7 : 5
                rowSpacing: 1
                StatusSymbol { alongside: controlPage.pairRadios; kind: "bluetooth"; activeStatus: controls.radio.status === "on" }
                Layout.fillWidth: true
                Label {
                    id: bluetoothTitle
                    Accessible.ignored: bluetoothButton.visible
                    Layout.fillWidth: controlPage.pairRadios
                    text: qsTr("Bluetooth")
                    color: theme.tokens.colors.text
                    font.bold: true
                    Accessible.role: Accessible.Heading
                }
                Label {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    font.pixelSize: parent.columns === 2 ? theme.tokens.font.small : theme.tokens.font.body
                    horizontalAlignment: parent.columns === 2 ? Text.AlignLeft : Text.AlignRight
                    wrapMode: Text.WordWrap
                    Accessible.name: details
                    text: controlPage.pairRadios && controls.radio.status === "unavailable"
                        ? qsTr("Unavailable") : details
                    readonly property string details: {
                        const radio = controls.radio
                        if (radio.status === "loading") return qsTr("Checking Bluetooth status…")
                        if (radio.status === "unavailable") return qsTr("Bluetooth service unavailable")
                        if (radio.status === "absent") return qsTr("No Bluetooth adapter")
                        if (radio.status === "off") return qsTr("Bluetooth off")
                        if (radio.count === 1) return qsTr("1 device connected")
                        return radio.count ? qsTr("%1 devices connected").arg(radio.count)
                            : qsTr("Bluetooth on · No connected devices")
                    }
                    color: theme.tokens.colors.muted
                }
            }
            Label {
                visible: text.length > 0
                Layout.fillWidth: true
                Layout.rightMargin: bluetoothButton.visible ? 18 : 0
                elide: Text.ElideRight
                textFormat: Text.PlainText
                text: {
                    const radio = controls.radio
                    if (!radio.count) return ""
                    const names = radio.names.map(name => name || qsTr("Unnamed device"))
                    const list = names.join(qsTr(", "))
                    return radio.count > names.length ? qsTr("%1, …").arg(list) : list
                }
                color: theme.tokens.colors.text
            }
        }
        ControlGroup {
            visible: controls.notificationController.centerAvailable
            RowLayout {
                Layout.fillWidth: true
                spacing: theme.tokens.space.sm
                ReceiptButton {
                    id: quietToggle
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.preferredHeight: 32
                    padding: 0
                    hoverEnabled: true
                    text: qsTr("Do Not Disturb")
                    checked: controls.notificationController.doNotDisturb
                    readonly property double untilMs: controls.notificationController.quietUntilMs
                    targetRevision: checked + "/" + untilMs
                    Accessible.role: Accessible.CheckBox
                    Accessible.checkable: true
                    Accessible.checked: checked
                    Accessible.description: quietDescription.text
                    onSubmit: accessible => controls.notificationController.centerAction(
                        controls, checked ? "resume" : "quiet", "", "", accessible)
                    background: Rectangle {
                        radius: height / 2
                        color: controls.rowFeedback(quietToggle)
                        border.width: quietToggle.visualFocus ? 2 : 0
                        border.color: theme.tokens.colors.focus
                    }
                    contentItem: RowLayout {
                        spacing: theme.tokens.space.sm
                        Rectangle {
                            implicitWidth: 32
                            implicitHeight: 32
                            radius: 16
                            color: !quietToggle.checked ? theme.tokens.colors.border
                                : theme.highContrast ? theme.tokens.colors.accent : "#7048c7"
                            PanelSymbol {
                                anchors.centerIn: parent
                                glyph: "notifications"
                                quiet: true
                                ink: !quietToggle.checked ? (theme.highContrast ? theme.tokens.colors.surface : theme.tokens.colors.text)
                                    : theme.highContrast ? theme.tokens.colors.onAccent : "white"
                            }
                        }
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 0
                            Label {
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                text: quietToggle.text
                                font.bold: true
                                color: theme.tokens.colors.text
                                elide: Text.ElideRight
                            }
                            Label {
                                id: quietDescription
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                text: !quietToggle.checked ? qsTr("Off")
                                    : quietToggle.untilMs > 0 ? qsTr("Until %1").arg(
                                        Qt.formatTime(new Date(quietToggle.untilMs), "HH:mm")) : qsTr("On")
                                color: theme.tokens.colors.muted
                                elide: Text.ElideRight
                                onTextChanged: if (controls.opened && controlPage.visible)
                                    Accessible.announce(quietToggle.text + " " + quietDescription.text, Accessible.Polite)
                            }
                        }
                    }
                }
                ReceiptButton {
                    text: qsTr("1 hour")
                    Accessible.name: qsTr("Turn on Do Not Disturb for 1 hour")
                    capsule: true
                    horizontalPadding: 12
                    Layout.preferredHeight: 30
                    targetRevision: quietToggle.targetRevision
                    onSubmit: accessible => controls.notificationController.centerAction(
                        controls, "quiet_hour", "", "", accessible)
                }
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: controls.notificationController.preferenceError === "save_failed"
                    ? qsTranslate("NotificationCenter", "Could not save Do Not Disturb. The change applies to this session.")
                    : controls.notificationController.preferenceError === "load_failed"
                        ? qsTranslate("NotificationCenter", "Could not load Do Not Disturb. It is off until you change it.") : ""
                color: theme.tokens.colors.errorStrong
                wrapMode: Text.WordWrap
            }
        }
        ReceiptButton {
            Layout.columnSpan: controlPage.columns
            id: clipboardButton
            readonly property bool tileMode: controlPage.tiles && controls.heightLimit >= 400
            hoverEnabled: true
            Layout.fillWidth: true
            Layout.preferredHeight: tileMode ? 52 : implicitHeight
            horizontalPadding: tileMode ? 10 : 6
            text: qsTr("Clipboard History")
            Accessible.name: text
            Accessible.description: controls.bridge.remoteSession ? qsTr("Local sessions only") : ""
            background: TileSurface {
                Rectangle {
                    anchors.fill: parent
                    radius: parent.radius
                    color: controls.rowFeedback(clipboardButton)
                    border.width: clipboardButton.visualFocus ? 2 : 0
                    border.color: theme.tokens.colors.focus
                }
            }
            contentItem: Label {
                text: controls.bridge.remoteSession ? qsTr("Clipboard History · Local only") : clipboardButton.text
                color: theme.tokens.colors.text
                verticalAlignment: Text.AlignVCenter
                font.bold: clipboardButton.tileMode
                leftPadding: clipboardButton.tileMode ? 39 : 26
                rightPadding: 22
                elide: Text.ElideRight
                StatusSymbol {
                    visible: clipboardButton.tileMode
                    anchors.verticalCenter: parent.verticalCenter
                    alongside: true
                    kind: "clipboard"
                }
                ControlGlyph {
                    visible: !clipboardButton.tileMode
                    anchors.centerIn: parent
                    anchors.horizontalCenterOffset: 11 - parent.width / 2
                    glyph: "clipboard"
                    ink: theme.tokens.colors.text
                }
                ControlGlyph {
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    glyph: "disclosure"
                    ink: theme.tokens.colors.muted
                }
            }
            onYChanged: if (controls.opened) Qt.callLater(controls.clipboardDiagnosticsChanged)
            onSubmit: controls.openClipboard()
        }
    }
}
