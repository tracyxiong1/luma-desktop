import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

Window {
    id: panel
    required property var bridge
    required property Component searchComponent
    readonly property Item systemAnchor: systemButton
    readonly property var systemPopup: systemButton.popup
    readonly property Item fileAnchor: fileButton
    readonly property var filePopup: fileButton.popup
    readonly property Item goAnchor: goButton
    readonly property var goPopup: goButton.popup
    readonly property int goIndex: 13
    readonly property int fileIndex: 12
    readonly property int systemIndex: 11
    readonly property Item searchAnchor: searchButton
    readonly property var searchPopup: searchLoader.item
    palette: Luma.ControlPalette { appearance: theme }
    visible: bridge.ready
    transientParent: null
    width: bridge.outputWidth
    height: 28
    title: "Luma Menu Bar"
    flags: Qt.FramelessWindowHint
    Component.onCompleted: bridge.bindPanelRoot(panel)
    color: "transparent"
    readonly property bool glass: theme.translucentMenuBar && !theme.highContrast
    readonly property color headerColor: glass ? "#071529" : theme.tokens.colors.header
    readonly property color foreground: glass ? "#ffffff" : theme.tokens.colors.text
    readonly property color hoverTint: glass ? "#1fffffff" : theme.tokens.colors.panel
    readonly property color selectedTint: glass ? "#3affffff" : theme.tokens.colors.selection
    readonly property bool compactHeaders: width < 480
    readonly property bool iconHeaders: width < 400
    Rectangle {
        anchors.fill: parent
        z: -1
        color: Qt.rgba(panel.headerColor.r, panel.headerColor.g, panel.headerColor.b,
                       panel.glass ? theme.tokens.material.menuBarTintAlpha : 1)
    }
    readonly property var notificationCenter: notificationLoader.item
    readonly property bool notificationCenterOpen: notificationCenter?.visible ?? false
    readonly property var controlCenter: controlLoader.item
    readonly property var appMenu: appMenuLoader.item
    readonly property var desktopMenu: desktopMenuLoader.item
    readonly property bool desktopMenuOpen: desktopMenu?.visible ?? false
    readonly property var menuHeaders: [desktopButton, windowButton, controlButton, notificationButton, appMenuButton, searchButton, systemButton, fileButton, goButton]
    readonly property Item hoveredHeader: menuHeaders.find(button => button.showIcon && button.hovered) ?? null
    readonly property Item focusedHeader: menuHeaders.find(button => button.showIcon && button.visualFocus) ?? null
    readonly property bool headerMenuOpen: desktopMenuOpen || notificationCenterOpen || (searchPopup?.visible ?? false) || (systemPopup?.visible ?? false) || (filePopup?.visible ?? false) || (goPopup?.visible ?? false)
        || (controlCenter?.visible ?? false) || (appMenu?.visible ?? false)
    property bool hoverHintReady: false
    readonly property Item hintHeader: {
        if (!visible || headerMenuOpen || menuHeaders.some(button => button.down)) return null
        if (hoveredHeader) return hoverHintReady ? hoveredHeader : null
        return active ? focusedHeader : null
    }
    onHoveredHeaderChanged: {
        hoverHintReady = false
        if (hoveredHeader) hintDelay.restart()
        else hintDelay.stop()
    }
    Timer { id: hintDelay; interval: 600; onTriggered: panel.hoverHintReady = true }
    Loader {
        id: hintLoader
        active: false
        sourceComponent: Window {
            id: hint
            transientParent: panel
            flags: Qt.ToolTip | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
            color: "transparent"
            visible: panel.hintHeader !== null
            width: Math.min(panel.width, Math.ceil(label.implicitWidth) + 2 * gap)
            height: label.implicitHeight + 2 * theme.tokens.space.xs
            readonly property int gap: theme.tokens.space.sm
            readonly property point anchorPosition: {
                const button = panel.hintHeader
                if (!button) return Qt.point(0, panel.height)
                const center = button.mapToItem(panel.contentItem, button.width / 2, 0).x
                return Qt.point(Math.max(0, Math.min(center - width / 2, panel.width - width)),
                                panel.height + theme.tokens.space.xxs)
            }
            function snapshot() {
                return visible ? {text: label.text, x: anchorPosition.x, y: anchorPosition.y,
                                  width: width, height: height, focused: active} : {}
            }
            Rectangle {
                anchors.fill: parent
                color: panel.palette.toolTipBase
                radius: theme.tokens.radius.medium
                border.color: theme.tokens.colors.border
            }
            Text {
                id: label
                anchors.fill: parent
                anchors.leftMargin: hint.gap; anchors.rightMargin: hint.gap
                verticalAlignment: Text.AlignVCenter
                text: panel.hintHeader?.Accessible.name ?? ""
                textFormat: Text.PlainText
                font.pixelSize: theme.tokens.font.small
                color: panel.palette.toolTipText
                elide: Text.ElideRight
                Accessible.ignored: true
            }
            onVisibleChanged: {
                if (visible) panel.bridge.positionPanelToolTip(hint, anchorPosition)
                Qt.callLater(panel.record)
            }
            onAnchorPositionChanged: if (visible) {
                panel.bridge.positionPanelToolTip(hint, anchorPosition)
                Qt.callLater(panel.record)
            }
        }
    }
    onHintHeaderChanged: {
        if (hintHeader) hintLoader.active = true
        Qt.callLater(panel.record)
    }
    property string clockText: Qt.formatDateTime(new Date(), width < 720 ? "HH:mm" : "ddd MMM d  HH:mm")
    function popupBottom(left, popupWidth) {
        const dock = bridge.dockGeometry
        const overlapsDock = bridge.dockPosition === "bottom" && dock.visible
            && left < dock.x + dock.width && left + popupWidth > dock.x
        return overlapsDock ? Math.min(bridge.outputHeight, dock.y) : bridge.outputHeight
    }
    function refreshClock() { clockText = Qt.formatDateTime(new Date(), width < 720 ? "HH:mm" : "ddd MMM d  HH:mm") }
    onWidthChanged: refreshClock()
    Timer { interval: 1000; running: panel.visible; repeat: true; onTriggered: panel.refreshClock() }
    // Keep the delegates stable while the exporter refreshes action states.
    readonly property var exportedRoots: bridge.gtkMenu.entries
        .map((row, index) => ({row, index})).filter(entry => entry.row.kind === "submenu" && entry.row.label)
    readonly property int rootLimit: appMenuButton.namedHeader && !statusLabel.reportingStartup
        ? Math.min(5, Math.max(0, Math.floor((width - 860) / 105))) : 0
    function headerAt(index) {
        if (index === systemIndex) return systemButton
        if (index === goIndex) return goButton
        if (index === fileIndex) return fileButton
        return index < 6 ? menuHeaders[index] : exportedButtons.itemAt(index - 6)
    }
    function rootGeometry() {
        const visible = []
        for (let i = 0; i < exportedButtons.count; ++i) {
            const button = exportedButtons.itemAt(i)
            if (!button?.visible) continue
            const pos = button.mapToItem(panel.contentItem, 0, 0)
            visible.push({label: button.text, x: pos.x, y: pos.y, width: button.width, height: button.height})
        }
        return visible
    }
    property int selectedMenu: 0
    function focusHeader(index, reason) {
        selectedMenu = index
        headerAt(index).forceActiveFocus(reason)
        record()
    }
    function selectMenu(direction) {
        const order = desktopMenuOpen ? [0, 1] : [systemIndex, fileIndex, goIndex, 4, 6, 7, 8, 9, 10, 0, 1, 5, 2, 3]
            .filter(i => headerAt(i)?.visible && headerAt(i).enabled)
        const next = order[(order.indexOf(selectedMenu) + direction + order.length) % order.length]
        if (desktopMenuOpen) {
            selectedMenu = next
            desktopMenu.alternatePage = selectedMenu === 1
            record()
        } else focusHeader(next, direction < 0 ? Qt.BacktabFocusReason : Qt.TabFocusReason)
    }
    function restoreAvailableHeader() {
        if (selectedMenu !== 4 || appMenuButton.visible || !bridge.panelRootFocused(panel))
            return
        focusHeader(3, Qt.BacktabFocusReason)
    }
    function pressMenu(index, button, trigger) {
        const same = selectedMenu === index
        if (!desktopMenuOpen) trigger?.begin()
        const menu = prepareMenu(index)
        if (!menu) {
            trigger?.cancel()
            return
        }
        if (menu.visible) {
            menu.closeOnHeaderRelease = same && !menu.pointerGestureActive
            menu.pressedHeaderIndex = index
            if (bridge.armPointerMenu(menu, button)) menu.pointerGestureActive = true
            return
        }
        if (trigger && bridge.popupCaptureTrigger(trigger.handle) === 2) {
            if (menu.openPointer(trigger.take())) bridge.releaseMenuButtonGrab(button)
        }
    }
    function clickMenu(trigger) {
        if (!desktopMenu || desktopMenuOpen) trigger.cancel()
        else desktopMenu.openPair(trigger.take(), bridge.capturePopupInput())
    }
    function prepareMenu(index) {
        selectedMenu = index
        desktopMenuLoader.active = true
        const menu = desktopMenu
        if (menu) {
            menu.alternatePage = index === 1
            if (!menu.visible) menu.originalWindow = bridge.menuInfo.window
        }
        return menu
    }
    function record() {
        const title = appMenuButton.namedHeader ? appMenuButton.contentItem : currentApp
        const app = title.mapToItem(panel.contentItem, 0, 0)
        const clock = timeLabel.mapToItem(panel.contentItem, 0, 0)
        bridge.recordTopPanel({width: width, height: height, name: currentApp.text,
            window: bridge.menuInfo.window, truncated: title.truncated, clock: clockText, compact: width < 720,
            header_hint: hintLoader.item?.snapshot() ?? {},
            application_geometry: {x: app.x, width: title.width},
            battery: {visible: batteryButton.visible, percentage: batteryButton.supply.percentage ?? -1,
                x: batteryButton.x + batteryButton.parent.x, width: batteryButton.width},
            clock_geometry: {x: clock.x, y: clock.y, width: timeLabel.width - timeLabel.rightPadding, height: timeLabel.height},
            startup_feedback: {visible: statusLabel.reportingStartup && statusLabel.visible,
                text: statusLabel.reportingStartup ? statusLabel.text : "", truncated: statusLabel.truncated,
                x: statusLabel.mapToItem(panel.contentItem, 0, 0).x, width: statusLabel.width},
            active: active, native_focused: bridge.panelRootFocused(panel), desktop_focused: desktopButton.activeFocus, window_focused: windowButton.activeFocus,
            selected_menu: selectedMenu === goIndex ? "go" : selectedMenu === fileIndex ? "file" : selectedMenu === systemIndex ? "system" : selectedMenu >= 6 ? "exported-" + (selectedMenu - 6) : ["desktops", "window", "controls", "notifications", "application", "search"][selectedMenu], input_transparent: (flags & Qt.WindowTransparentForInput) !== 0,
            application_menu: {headers: rootGeometry(), visible: appMenuButton.visible, label: appMenuButton.text, instantiated: !!appMenu, opened: appMenu?.visible ?? false,
                focused: appMenu ? bridge.windowMenuFocused(appMenu) : false,
                opening: appMenu ? bridge.windowMenuOpening(appMenu) : "", window: bridge.gtkMenu.window,
                entries: bridge.gtkMenu.entries, depth: appMenu?.depth ?? 0, title: appMenu?.page.title ?? "",
                preparing: appMenu?.preparing ?? false, loading: appMenu?.showLoading ?? false,
                selection: appMenu?.selection ?? -1,
                label_fits: appMenuButton.availableWidth >= appMenuButton.contentItem.implicitWidth,
                button: {x: appMenuButton.x + appMenuButton.parent.x,
                    y: appMenuButton.y + appMenuButton.parent.y, width: appMenuButton.width, height: appMenuButton.height}},
            desktop_button: {x: desktopButton.x + desktopButton.parent.x, y: desktopButton.y + desktopButton.parent.y, width: desktopButton.width, height: desktopButton.height},
            window_button: {x: windowButton.x + windowButton.parent.x, y: windowButton.y + windowButton.parent.y, width: windowButton.width, height: windowButton.height},
            notification_button: {x: notificationButton.x + notificationButton.parent.x, y: notificationButton.y + notificationButton.parent.y,
                width: notificationButton.width, height: notificationButton.height, focused: notificationButton.activeFocus},
            notification_center: {instantiated: !!notificationCenter, visible: notificationCenterOpen,
                native_focused: notificationCenter ? bridge.windowMenuFocused(notificationCenter) : false,
                opening: notificationCenter ? bridge.windowMenuOpening(notificationCenter) : "",
                quiet: notifications.doNotDisturb, count: notificationCenter?.recentCount ?? 0,
                quiet_until_ms: notifications.quietUntilMs,
                search_open: notificationCenter?.searchOpen ?? false,
                x: notificationCenter?.parentPosition.x ?? 0, y: notificationCenter?.parentPosition.y ?? panel.height},
            go_button: {visible: goButton.visible, x: goButton.x + goButton.parent.x,
                y: goButton.y + goButton.parent.y, width: goButton.width, height: goButton.height},
            file_button: {visible: fileButton.visible, x: fileButton.x + fileButton.parent.x,
                y: fileButton.y + fileButton.parent.y, width: fileButton.width, height: fileButton.height},
            system_button: {visible: systemButton.visible, x: systemButton.x + systemButton.parent.x,
                y: systemButton.y + systemButton.parent.y, width: systemButton.width, height: systemButton.height},
            search_button: {visible: searchButton.visible, x: searchButton.x + searchButton.parent.x,
                y: searchButton.y + searchButton.parent.y, width: searchButton.width, height: searchButton.height},
            control_button: {x: controlButton.x + controlButton.parent.x, y: controlButton.y + controlButton.parent.y,
                width: controlButton.width, height: controlButton.height, focused: controlButton.activeFocus},
            control_center: {visible: controlCenter?.visible ?? false,
                native_focused: controlCenter ? bridge.windowMenuFocused(controlCenter) : false,
                opening: controlCenter ? bridge.windowMenuOpening(controlCenter) : "",
                lock_button: controlCenter ? controlCenter.lockGeometry() : null,
                clipboard: controlCenter ? controlCenter.clipboardGeometry() : {}},
            menu: {instantiated: !!desktopMenu, pointer_gesture: desktopMenu?.pointerGestureActive ?? false,
                pointer_release: desktopMenu?.lastPointerRelease ?? {}, page: desktopMenu?.alternatePage ? "window" : "desktops",
                window: desktopMenu?.originalWindow ?? "", visible: desktopMenuOpen,
                native_focused: desktopMenu ? bridge.windowMenuFocused(desktopMenu) : false,
                opening: desktopMenu ? bridge.launchMenuOpening(desktopMenu) : "",
                actions: desktopMenu ? desktopMenu.actionSnapshot(panel.contentItem) : [],
                focused_action: desktopMenu?.focusedAction ?? ""}})
    }
    onFrameSwapped: record()
    Connections {
        target: bridge.gtkMenu
        function onChanged() { Qt.callLater(panel.record) }
    }
    Connections {
        target: bridge
        function onChanged() { Qt.callLater(panel.record) }
        function onNativeFocusChanged() { Qt.callLater(panel.restoreAvailableHeader) }
        function onPopupPointerHeaderPressed(popup, index) {
            if (popup !== desktopMenu) return
            panel.pressMenu(index, index === 0 ? desktopButton : windowButton, null)
        }
        function onPopupPointerMoved(popup, x, y, held) {
            if (popup !== desktopMenu || !desktopMenuOpen || desktopMenu.pendingAction.length) return
            const point = panel.contentItem.mapFromGlobal(x, y)
            const buttons = [desktopButton, windowButton]
            for (let index = 0; index < buttons.length; ++index) {
                const button = buttons[index]
                const origin = button.mapToItem(panel.contentItem, 0, 0)
                if (point.x >= origin.x && point.y >= origin.y
                        && point.x < origin.x + button.width && point.y < origin.y + button.height) {
                    panel.selectedMenu = index
                    desktopMenu.alternatePage = index === 1
                    return
                }
            }
            desktopMenu.movePointerAt(x, y, held)
        }
        function onPopupPointerReleased(popup, x, y, receipt) {
            if (popup && popup === desktopMenu) desktopMenu.releasePointerAt(x, y, receipt)
        }
        function onDockPointerPressed() {
            if (panel.appMenu?.visible) panel.appMenu.close()
        }
        function onPanelRootEntered(root) {
            if (root === panel) { panel.selectedMenu = 0; desktopButton.forceActiveFocus(Qt.TabFocusReason) }
        }
    }
    Rectangle { visible: !panel.glass; anchors.bottom: parent.bottom; width: parent.width; height: 1; color: theme.tokens.colors.border }
    // Keep the full panel height clickable, including the top screen edge.
    component HeaderHighlight: Item {
        required property color color
        property real trailingInset: 0
        Rectangle {
            anchors.fill: parent
            anchors.topMargin: 2
            anchors.bottomMargin: 2
            anchors.rightMargin: parent.trailingInset
            radius: theme.tokens.radius.medium
            color: parent.color
            border.width: theme.highContrast && color.a > 0 ? 1 : 0
            border.color: panel.foreground
        }
    }
    component MenuHeader: ToolButton {
        id: header
        property string compactIcon: ""
        signal openFromKeyboard()
        Keys.onPressed: event => {
            if ((event.key === Qt.Key_Home || event.key === Qt.Key_End)
                    && !(event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) {
                event.accepted = true
                const first = event.key === Qt.Key_Home
                panel.focusHeader(first ? (appMenuButton.visible ? 4 : 0) : 3,
                    first ? Qt.BacktabFocusReason : Qt.TabFocusReason)
                return
            }
            if (event.key !== Qt.Key_Down && event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter)
                return
            event.accepted = true
            if (!event.isAutoRepeat) header.openFromKeyboard()
        }
        readonly property bool showIcon: compactIcon === "search" || compactIcon === "controls" || compactIcon === "notifications"
            || (panel.iconHeaders && compactIcon.length > 0)
        palette.buttonText: panel.foreground
        palette.windowText: panel.foreground
        font.pixelSize: theme.tokens.font.body
        Layout.fillHeight: true
        Layout.maximumHeight: panel.height
        Layout.preferredWidth: showIcon ? 28 : -1
        Binding on leftPadding { when: panel.compactHeaders; value: theme.tokens.space.xxs }
        Binding on rightPadding { when: panel.compactHeaders; value: theme.tokens.space.xxs }
        Canvas {
            anchors.centerIn: parent
            // A fixed backing size survives output changes without a new Qt screen.
            readonly property int density: 2
            width: 18 * density
            height: width
            scale: 1 / density
            visible: header.showIcon
            Accessible.ignored: true
            readonly property bool quiet: header.compactIcon === "notifications" && notifications.doNotDisturb
            onQuietChanged: requestPaint()
            readonly property color ink: panel.foreground
            onInkChanged: requestPaint()
            onVisibleChanged: if (visible) requestPaint()
            onPaint: {
                const pen = getContext("2d")
                pen.reset()
                pen.scale(density, density)
                pen.strokeStyle = ink
                pen.lineWidth = 1.4
                pen.lineCap = "round"
                pen.lineJoin = "round"
                pen.beginPath()
                switch (header.compactIcon) {
                case "search":
                    pen.lineWidth = 1.65
                    pen.arc(7.5, 7.5, 5.1, 0, 2 * Math.PI)
                    pen.moveTo(11.4, 11.4)
                    pen.lineTo(15.5, 15.5)
                    break
                case "desktops":
                    pen.rect(2.5, 3.5, 5, 4)
                    pen.rect(10.5, 3.5, 5, 4)
                    pen.rect(2.5, 10.5, 5, 4)
                    pen.rect(10.5, 10.5, 5, 4)
                    break
                case "windows":
                    pen.rect(2.5, 6.5, 10, 8)
                    pen.moveTo(5.5, 4)
                    pen.lineTo(15.5, 4)
                    pen.lineTo(15.5, 11.5)
                    break
                case "controls":
                    pen.fillStyle = ink
                    pen.roundedRect(1, 1.5, 16, 6.5, 3.25, 3.25)
                    pen.fill()
                    pen.globalCompositeOperation = "destination-out"
                    pen.beginPath()
                    pen.arc(4.5, 4.75, 2.1, 0, 2 * Math.PI)
                    pen.fill()
                    pen.globalCompositeOperation = "source-over"
                    pen.beginPath()
                    pen.roundedRect(1.7, 10.5, 14.6, 5.5, 2.75, 2.75)
                    pen.stroke()
                    pen.beginPath()
                    pen.arc(13.3, 13.25, 1.65, 0, 2 * Math.PI)
                    pen.fill()
                    return
                case "notifications":
                    if (quiet) {
                        // The cutout is transparent on both solid and glass panels.
                        pen.fillStyle = ink
                        pen.moveTo(8, 1.5)
                        pen.bezierCurveTo(-1, 3, 0, 16.5, 9, 16.5)
                        pen.bezierCurveTo(12.5, 16.5, 15.5, 14, 16.5, 10.5)
                        pen.bezierCurveTo(10.5, 13, 5.5, 7.5, 8, 1.5)
                        pen.closePath()
                        pen.fill()
                        return
                    }
                    pen.lineWidth = 1.7
                    pen.moveTo(3, 13)
                    pen.quadraticCurveTo(4.5, 11, 4.5, 8)
                    pen.bezierCurveTo(4.5, 1, 13.5, 1, 13.5, 8)
                    pen.quadraticCurveTo(13.5, 11, 15, 13)
                    pen.closePath()
                    pen.moveTo(9, 2.5)
                    pen.lineTo(9, 1.5)
                    pen.moveTo(7.5, 15.5)
                    pen.quadraticCurveTo(9, 17, 10.5, 15.5)
                    break
                }
                pen.stroke()
            }
        }
    }
    component CatalogHeader: MenuHeader {
        id: catalogHeader
        required property int menuIndex
        readonly property var popup: catalogLoader.item
        PopupTrigger { id: catalogPress; bridge: panel.bridge }
        function ensurePopup() {
            catalogLoader.active = true
            return catalogLoader.item
        }
        onPressed: { panel.selectedMenu = catalogHeader.menuIndex; catalogPress.begin() }
        onClicked: {
            const press = catalogPress.take()
            const release = panel.bridge.capturePopupInput()
            const popup = ensurePopup()
            if (popup) popup.openPair(press, release)
            else {
                panel.bridge.releasePopupCapture(press)
                panel.bridge.releasePopupCapture(release)
            }
        }
        onCanceled: catalogPress.cancel()
        onActiveFocusChanged: {
            if (!activeFocus) catalogPress.cancel()
            else panel.selectedMenu = catalogHeader.menuIndex
            panel.record()
        }
        onVisibleChanged: if (!visible) {
            catalogPress.cancel()
            catalogHeader.popup?.close()
            if (panel.selectedMenu === catalogHeader.menuIndex && panel.bridge.panelRootFocused(panel))
                panel.focusHeader(0, Qt.TabFocusReason)
        }
        Keys.onLeftPressed: panel.selectMenu(-1)
        Keys.onRightPressed: panel.selectMenu(1)
        Keys.onTabPressed: panel.selectMenu(1)
        Keys.onBacktabPressed: panel.selectMenu(-1)
        onOpenFromKeyboard: ensurePopup()?.openKey()
        Accessible.onPressAction: { catalogPress.cancel(); ensurePopup()?.openAccessible() }
        background: HeaderHighlight {
            color: catalogHeader.down || catalogHeader.visualFocus || catalogHeader.popup?.visible
                ? panel.selectedTint : catalogHeader.hovered ? panel.hoverTint : theme.tokens.colors.transparent
        }
        Loader { id: catalogLoader; active: false; sourceComponent: panel.searchComponent }
    }
    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: panel.iconHeaders ? theme.tokens.space.sm
            : panel.compactHeaders ? theme.tokens.space.md : theme.tokens.space.section
        anchors.rightMargin: 0
        spacing: panel.iconHeaders ? theme.tokens.space.xxs
            : panel.compactHeaders ? theme.tokens.space.xs : theme.tokens.space.md
        CatalogHeader {
            id: systemButton
            menuIndex: panel.systemIndex
            visible: !panel.compactHeaders
            text: "✦"
            font.pixelSize: 20
            font.bold: true
            padding: 0
            Layout.preferredWidth: 24
            Accessible.name: qsTr("Luma desktop actions")
        }
        Label {
            id: currentApp
            visible: !appMenuButton.namedHeader
            Layout.fillWidth: panel.compactHeaders
            Layout.maximumWidth: panel.compactHeaders ? panel.width : Math.min(300, panel.width * 0.32)
            Layout.minimumWidth: 0
            text: panel.bridge.tileMessage || panel.bridge.menuInfo.name
            textFormat: Text.PlainText
            elide: Text.ElideRight
            font.bold: true
            color: panel.foreground
            Accessible.name: panel.bridge.tileMessage || ("Current application: " + text)
        }
        MenuHeader {
            id: appMenuButton
            visible: panel.bridge.gtkMenu.entries.length > 0
            onVisibleChanged: {
                if (!visible) {
                    appMenuPress.cancel()
                    Qt.callLater(panel.restoreAvailableHeader)
                }
            }
            readonly property bool namedHeader: visible && panel.width >= 720
                && !panel.bridge.tileMessage && !!panel.bridge.menuInfo.name
            text: namedHeader ? panel.bridge.menuInfo.name : panel.compactHeaders ? qsTr("App") : qsTr("App Menu")
            Layout.maximumWidth: namedHeader ? Math.min(300, panel.width * 0.32) : Infinity
            font.bold: namedHeader
            contentItem: Text {
                text: appMenuButton.text
                font: appMenuButton.font
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: panel.foreground
                verticalAlignment: Text.AlignVCenter
            }
            background: HeaderHighlight {
                color: appMenuButton.down || appMenuButton.visualFocus || (panel.appMenu?.visible && !panel.appMenu.directRoot)
                    ? panel.selectedTint : appMenuButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
            Accessible.name: qsTr("Application Menu")
            PopupTrigger { id: appMenuPress; bridge: panel.bridge }
            function ensurePopup() {
                appMenuLoader.active = true
                return appMenuLoader.item
            }
            onPressed: { panel.selectedMenu = 4; appMenuPress.begin() }
            onClicked: {
                const press = appMenuPress.take()
                const release = panel.bridge.capturePopupInput()
                const popup = ensurePopup()
                if (popup) popup.openPair(press, release)
                else {
                    panel.bridge.releasePopupCapture(press)
                    panel.bridge.releasePopupCapture(release)
                }
            }
            onCanceled: appMenuPress.cancel()
            onActiveFocusChanged: {
                if (!activeFocus) appMenuPress.cancel()
                else panel.selectedMenu = 4
            }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: ensurePopup()?.openKey()
            Accessible.onPressAction: { appMenuPress.cancel(); ensurePopup()?.openAccessible() }
            Loader {
                id: appMenuLoader
                active: false
                onLoaded: Qt.callLater(panel.record)
                sourceComponent: Component {
                    GtkApplicationMenu {
                        parent: appMenuButton
                        bridge: panel.bridge
                        bottomLimit: panel.popupBottom(parentPosition.x, width)
                        parentPosition: Qt.point(Math.max(0, Math.min(panel.width - width,
                            directRoot?.left ?? (appMenuButton.x + appMenuButton.parent.x))), panel.height)
                        onOpened: Qt.callLater(panel.record)
                        onClosed: Qt.callLater(panel.record)
                        onDepthChanged: Qt.callLater(panel.record)
                        onPreparingChanged: Qt.callLater(panel.record)
                        onShowLoadingChanged: Qt.callLater(panel.record)
                        onSelectionChanged: Qt.callLater(panel.record)
                    }
                }
            }
        }
        Repeater {
            id: exportedButtons
            model: 5
            delegate: MenuHeader {
                id: rootButton
                required property int index
                readonly property var entry: panel.exportedRoots[index]
                visible: index < panel.rootLimit && !!entry
                enabled: visible && entry?.row.enabled !== false
                text: entry?.row.label ?? ""
                Accessible.name: text
                Layout.maximumWidth: 100
                contentItem: Text {
                    text: rootButton.text
                    font: rootButton.font
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: rootButton.enabled ? panel.foreground : theme.tokens.colors.disabled
                    verticalAlignment: Text.AlignVCenter
                }
                background: HeaderHighlight {
                    color: rootButton.down || rootButton.visualFocus
                        || (panel.appMenu?.visible && panel.appMenu.directRoot?.index === rootButton.entry?.index)
                        ? panel.selectedTint : rootButton.hovered ? panel.hoverTint : "transparent"
                }
                PopupTrigger { id: rootPress; bridge: panel.bridge }
                function target() {
                    return {index: entry.index, label: text, menuId: entry.row.menu_id,
                            left: x + parent.x, window: panel.bridge.gtkMenu.window}
                }
                onPressed: { panel.selectedMenu = 6 + index; rootPress.begin() }
                onClicked: {
                    const press = rootPress.take()
                    if (press) appMenuButton.ensurePopup().openPair(press, panel.bridge.capturePopupInput(), target())
                }
                onCanceled: rootPress.cancel()
                onEntryChanged: { rootPress.cancel(); Qt.callLater(panel.record) }
                onEnabledChanged: {
                    if (!enabled) {
                        rootPress.cancel()
                        if (panel.selectedMenu === 6 + index && panel.bridge.panelRootFocused(panel))
                            panel.focusHeader(appMenuButton.visible ? 4 : 3, Qt.BacktabFocusReason)
                    }
                }
                onActiveFocusChanged: {
                    if (activeFocus) panel.selectedMenu = 6 + index
                    else rootPress.cancel()
                }
                Keys.onLeftPressed: panel.selectMenu(-1)
                Keys.onRightPressed: panel.selectMenu(1)
                Keys.onTabPressed: panel.selectMenu(1)
                Keys.onBacktabPressed: panel.selectMenu(-1)
                onOpenFromKeyboard: appMenuButton.ensurePopup().openKey(target())
                Accessible.onPressAction: if (enabled) appMenuButton.ensurePopup().openAccessible(target())
            }
        }
        CatalogHeader {
            id: fileButton
            menuIndex: panel.fileIndex
            text: qsTr("File")
            visible: panel.width >= 720 && !panel.bridge.menuInfo.window && !appMenuButton.visible
                && panel.bridge.directory.filesMenuAvailable
            Accessible.name: qsTr("File")
        }
        CatalogHeader {
            id: goButton
            menuIndex: panel.goIndex
            text: qsTr("Go")
            visible: fileButton.visible && panel.width >= 800
            Accessible.name: qsTr("Go")
        }
        MenuHeader {
            id: desktopButton
            compactIcon: "desktops"
            text: showIcon ? "" : qsTr("Spaces")
            hoverEnabled: true
            onHoveredChanged: {
                if (hovered && panel.desktopMenuOpen && !desktopMenu.pendingAction.length) {
                    panel.selectedMenu = 0
                    desktopMenu.alternatePage = false
                }
            }
            Accessible.name: "Desktops menu"
            PopupTrigger { id: desktopPress; bridge: panel.bridge }
            onPressed: panel.pressMenu(0, desktopButton, desktopPress)
            onClicked: panel.clickMenu(desktopPress)
            onCanceled: desktopPress.cancel()
            onActiveFocusChanged: { if (!activeFocus) desktopPress.cancel(); panel.record() }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: panel.prepareMenu(0)?.openKey()
            Accessible.onPressAction: { desktopPress.cancel(); panel.prepareMenu(0)?.openAccessible() }
            background: HeaderHighlight { color: (desktopButton.down || desktopButton.visualFocus || (panel.desktopMenuOpen && !desktopMenu.alternatePage)) ? panel.selectedTint : desktopButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent }
            Loader {
                id: desktopMenuLoader
                active: false
                sourceComponent: WorkspaceMenu {
                    id: barWorkspaceMenu
                    bridge: panel.bridge
                    property string originalWindow: ""
                    pointerHeaders: [desktopButton, windowButton]
                    navigationEnabled: true
                    onNavigate: direction => panel.selectMenu(direction)
                    alternateContent: Component {
                        WindowMenuContent { bridge: panel.bridge; menu: barWorkspaceMenu; windowTarget: barWorkspaceMenu.originalWindow }
                    }
                    parent: desktopButton
                    explicitPosition: true
                    readonly property Item anchorHeader: alternatePage ? windowButton : desktopButton
                    parentPosition: Qt.point(Math.max(0, Math.min(panel.width - width,
                        anchorHeader.x + anchorHeader.parent.x)), panel.height)
                    readonly property int heightLimit: Math.max(1, Math.min(480, Math.ceil(alternatePage ? alternateHeight : desktopHeight), panel.bridge.outputHeight - 48,
                        panel.popupBottom(parentPosition.x, width) - parentPosition.y - theme.tokens.space.sm))
                    height: heightLimit
                    function fitHeight() {
                        // The Wayland window can finish resizing before the popup frame.
                        if (!opened || nativeMenuWindow?.height !== heightLimit) return
                        const frame = contentItem.parent
                        if (frame && frame === background.parent && frame.height !== heightLimit)
                            frame.height = heightLimit
                        Qt.callLater(revealFocus)
                    }
                    onHeightLimitChanged: {
                        if (opened) panel.bridge.repositionPopup(barWorkspaceMenu, width, heightLimit)
                        Qt.callLater(fitHeight)
                    }
                    onDiagnosticsChanged: Qt.callLater(panel.record)
                    Connections {
                        target: barWorkspaceMenu.nativeMenuWindow
                        function onHeightChanged() { Qt.callLater(barWorkspaceMenu.fitHeight) }
                        function onXChanged() { Qt.callLater(panel.record) }
                    }
                }
            }
        }
        MenuHeader {
            id: windowButton
            compactIcon: "windows"
            text: showIcon ? "" : qsTr("Window")
            hoverEnabled: true
            onHoveredChanged: {
                if (hovered && panel.desktopMenuOpen && !desktopMenu.pendingAction.length) {
                    panel.selectedMenu = 1
                    desktopMenu.alternatePage = true
                }
            }
            Accessible.name: "Window menu"
            PopupTrigger { id: windowPress; bridge: panel.bridge }
            onPressed: panel.pressMenu(1, windowButton, windowPress)
            onClicked: panel.clickMenu(windowPress)
            onCanceled: windowPress.cancel()
            onActiveFocusChanged: { if (!activeFocus) windowPress.cancel(); panel.record() }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: panel.prepareMenu(1)?.openKey()
            Accessible.onPressAction: { windowPress.cancel(); panel.prepareMenu(1)?.openAccessible() }
            background: HeaderHighlight {
                color: (windowButton.down || windowButton.visualFocus || (panel.desktopMenuOpen && desktopMenu.alternatePage))
                    ? panel.selectedTint : windowButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
        }
        Item { Layout.fillWidth: true; visible: !panel.compactHeaders }
        Label {
            id: statusLabel
            readonly property var startup: panel.bridge.startupFeedback
            readonly property bool reportingStartup: startup.count > 0
            visible: panel.width >= 480 && reportingStartup
            Layout.maximumWidth: reportingStartup ? Math.min(240, Math.floor(panel.width * 0.26)) : implicitWidth
            text: !reportingStartup ? "Desktop " + panel.bridge.menuInfo.desktop
                : startup.count > 1 ? qsTr("Starting %1 apps…").arg(startup.count)
                : startup.name ? qsTr("Starting %1…").arg(startup.name) : qsTr("Starting an app…")
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: panel.foreground
            Accessible.focusable: false
            Accessible.role: reportingStartup ? Accessible.Notification : Accessible.StaticText
            onTextChanged: if (reportingStartup && visible) Accessible.announce(text, Accessible.Polite)
        }
        ToolButton {
            id: batteryButton
            readonly property var supply: panel.bridge.panelPower.view
            readonly property bool charging: supply.state === 1
            visible: panel.width >= 720 && supply.status === "ready" && supply.percentage >= 0
            Layout.preferredWidth: 34
            Layout.fillHeight: true
            focusPolicy: Qt.NoFocus
            hoverEnabled: true
            padding: 0
            Accessible.name: (supply.ups ? qsTr("UPS %1%") : qsTr("Battery %1%")).arg(supply.percentage ?? 0)
            Accessible.description: charging ? qsTr("Charging") : supply.warning ? qsTr("Low power") : qsTr("Open Control Center")
            ToolTip.visible: hovered && !down && !panel.controlCenter?.visible
            ToolTip.delay: 500
            ToolTip.text: Accessible.name + (charging || supply.warning ? " · " + Accessible.description : "")
            PopupTrigger { id: batteryPress; bridge: panel.bridge }
            onPressed: batteryPress.begin()
            onCanceled: batteryPress.cancel()
            onClicked: controlButton.openControls(batteryPress)
            Accessible.onPressAction: { batteryPress.cancel(); controlButton.ensurePopup()?.openAccessible() }
            onSupplyChanged: Qt.callLater(panel.record)
            onVisibleChanged: {
                if (!visible) batteryPress.cancel()
                Qt.callLater(panel.record)
            }
            background: HeaderHighlight {
                color: batteryButton.down ? panel.selectedTint : batteryButton.hovered ? panel.hoverTint : "transparent"
            }
            Canvas {
                anchors.centerIn: parent
                width: 52
                height: 28
                scale: 0.5
                readonly property var level: batteryButton.supply
                readonly property color ink: panel.foreground
                onLevelChanged: requestPaint()
                onInkChanged: requestPaint()
                onVisibleChanged: if (visible) requestPaint()
                onPaint: {
                    const pen = getContext("2d")
                    pen.reset()
                    pen.scale(2, 2)
                    pen.strokeStyle = ink
                    pen.fillStyle = ink
                    pen.globalAlpha = theme.highContrast ? 1 : 0.75
                    pen.beginPath()
                    pen.roundedRect(1, 1.5, 21, 11, 3, 3)
                    pen.stroke()
                    pen.beginPath()
                    pen.arc(23.5, 7, 2, -Math.PI/2, Math.PI/2)
                    pen.fill()
                    pen.globalAlpha = 1
                    const fill = 18 * (level.percentage ?? 0) / 100
                    if (fill > 0) {
                        if (level.warning && !theme.highContrast) pen.fillStyle = "#ff453a"
                        pen.beginPath()
                        pen.roundedRect(2.5, 3, fill, 8, Math.min(1.5, fill/2), 1.5)
                        pen.fill()
                    }
                    if (level.state === 1) {
                        pen.beginPath()
                        pen.moveTo(13, 0)
                        pen.lineTo(7.5, 8)
                        pen.lineTo(11, 8)
                        pen.lineTo(10, 14)
                        pen.lineTo(16, 6)
                        pen.lineTo(12, 6)
                        pen.closePath()
                        pen.globalCompositeOperation = "destination-out"
                        pen.lineWidth = 2
                        pen.stroke()
                        pen.globalCompositeOperation = "source-over"
                        pen.fillStyle = ink
                        pen.fill()
                    }
                }
            }
        }
        MenuHeader {
            id: searchButton
            compactIcon: "search"
            visible: panel.width >= 720
            onVisibleChanged: if (!visible) {
                searchPress.cancel()
                if (panel.selectedMenu === 5 && panel.bridge.panelRootFocused(panel))
                    panel.focusHeader(2, Qt.TabFocusReason)
            }
            Accessible.name: qsTr("Search")
            hoverEnabled: true
            PopupTrigger { id: searchPress; bridge: panel.bridge }
            function ensurePopup() {
                searchLoader.active = true
                return searchLoader.item
            }
            onPressed: { panel.selectedMenu = 5; searchPress.begin() }
            onClicked: {
                const press = searchPress.take()
                const release = panel.bridge.capturePopupInput()
                const popup = ensurePopup()
                if (popup) popup.openPair(press, release)
                else {
                    panel.bridge.releasePopupCapture(press)
                    panel.bridge.releasePopupCapture(release)
                }
            }
            onCanceled: searchPress.cancel()
            onActiveFocusChanged: {
                if (!activeFocus) searchPress.cancel()
                else panel.selectedMenu = 5
                panel.record()
            }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: ensurePopup()?.openKey()
            Accessible.onPressAction: { searchPress.cancel(); ensurePopup()?.openAccessible() }
            background: HeaderHighlight {
                color: searchButton.down || searchButton.visualFocus || panel.searchPopup?.visible
                    ? panel.selectedTint : searchButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
            Loader {
                id: searchLoader
                active: false
                sourceComponent: panel.searchComponent
            }
        }
        MenuHeader {
            id: controlButton
            compactIcon: "controls"
            text: showIcon ? "" : qsTr("Controls")
            Accessible.name: qsTr("Control Center")
            hoverEnabled: true
            PopupTrigger { id: controlPress; bridge: panel.bridge }
            function ensurePopup() {
                controlLoader.active = true
                return controlLoader.item
            }
            onPressed: { panel.selectedMenu = 2; controlPress.begin() }
            onClicked: {
                openControls(controlPress)
            }
            function openControls(trigger) {
                const press = trigger.take()
                const release = panel.bridge.capturePopupInput()
                const popup = ensurePopup()
                if (popup) popup.openPair(press, release)
                else {
                    panel.bridge.releasePopupCapture(press)
                    panel.bridge.releasePopupCapture(release)
                }
            }
            onCanceled: controlPress.cancel()
            onActiveFocusChanged: {
                if (!activeFocus) controlPress.cancel()
                else panel.selectedMenu = 2
                panel.record()
            }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: ensurePopup()?.openKey()
            Accessible.onPressAction: { controlPress.cancel(); ensurePopup()?.openAccessible() }
            background: HeaderHighlight {
                color: controlButton.down || controlButton.visualFocus || panel.controlCenter?.visible
                    ? panel.selectedTint : controlButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
            Loader {
                id: controlLoader
                active: false
                sourceComponent: Component {
                    ControlCenter {
                        parent: controlButton
                        bridge: panel.bridge
                        readonly property var services: bridge.controlServices
                        audio: services.audio
                        bluetooth: services.bluetooth
                        network: services.network
                        power: panel.bridge.panelPower
                        profiles: services.profiles
                        bottomLimit: panel.popupBottom(parentPosition.x, width)
                        parentPosition: Qt.point(Math.max(0, controlButton.x + controlButton.parent.x
                            + controlButton.width - width), panel.height)
                        onOpened: Qt.callLater(panel.record)
                        onClosed: Qt.callLater(panel.record)
                        onClipboardDiagnosticsChanged: Qt.callLater(panel.record)
                    }
                }
            }
        }
        MenuHeader {
            id: notificationButton
            compactIcon: "notifications"
            text: showIcon ? "" : panel.compactHeaders ? qsTr("Alerts") : qsTr("Notifications")
            hoverEnabled: true
            Accessible.name: qsTr("Notifications")
            Accessible.description: notifications.doNotDisturb ? qsTr("Do Not Disturb is on") : ""
            PopupTrigger { id: notificationPress; bridge: panel.bridge }
            Accessible.pressed: notificationPress.handle.length > 0
            function ensurePopup() {
                notificationLoader.active = true
                return notificationLoader.item
            }
            onPressed: { panel.selectedMenu = 3; notificationPress.begin() }
            property bool fromClock: false
            onClicked: openNotifications(notificationPress, false)
            function openNotifications(trigger, clock) {
                fromClock = clock
                const press = trigger.take()
                const release = panel.bridge.capturePopupInput()
                const popup = ensurePopup()
                if (popup) popup.openPair(press, release)
                else {
                    panel.bridge.releasePopupCapture(press)
                    panel.bridge.releasePopupCapture(release)
                }
            }
            onCanceled: notificationPress.cancel()
            onActiveFocusChanged: {
                if (!activeFocus) notificationPress.cancel()
                else panel.selectedMenu = 3
                panel.record()
            }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: ensurePopup()?.openKey()
            Accessible.onPressAction: { notificationPress.cancel(); ensurePopup()?.openAccessible() }
            background: HeaderHighlight {
                color: notificationButton.down || notificationButton.visualFocus || (panel.notificationCenterOpen && !notificationButton.fromClock)
                    ? panel.selectedTint : notificationButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
            Loader {
                id: notificationLoader
                active: false
                sourceComponent: Component {
                    NotificationCenter {
                        parent: notificationButton
                        bridge: panel.bridge
                        controller: notifications
                        bottomLimit: panel.popupBottom(parentPosition.x, width)
                        readonly property Item anchorButton: notificationButton.fromClock ? timeLabel : notificationButton
                        parentPosition: Qt.point(Math.max(0, anchorButton.x + anchorButton.parent.x
                            + anchorButton.width - (notificationButton.fromClock ? timeLabel.rightPadding : 0) - widthLimit), panel.height)
                        onClosed: notificationButton.fromClock = false
                        onDiagnosticsChanged: Qt.callLater(panel.record)
                    }
                }
            }
        }
        ToolButton {
            id: timeLabel
            Layout.fillHeight: true
            Layout.maximumHeight: panel.height
            padding: 0
            leftPadding: panel.compactHeaders ? 0 : 6
            rightPadding: parent.anchors.leftMargin
            focusPolicy: Qt.NoFocus
            hoverEnabled: true
            text: panel.clockText
            Accessible.name: qsTr("Time: %1").arg(text)
            Accessible.description: qsTr("Open Notification Center")
            PopupTrigger { id: clockPress; bridge: panel.bridge }
            onPressed: clockPress.begin()
            onCanceled: clockPress.cancel()
            onClicked: notificationButton.openNotifications(clockPress, true)
            Accessible.onPressAction: {
                clockPress.cancel()
                notificationButton.fromClock = true
                notificationButton.ensurePopup()?.openAccessible()
            }
            contentItem: Label {
                text: timeLabel.text
                font.weight: Font.Medium
                color: panel.foreground
                verticalAlignment: Text.AlignVCenter
                Accessible.ignored: true
            }
            background: HeaderHighlight {
                trailingInset: Math.max(0, timeLabel.rightPadding - 6)
                color: timeLabel.down || (notificationButton.fromClock && panel.notificationCenterOpen)
                    ? panel.selectedTint : timeLabel.hovered ? panel.hoverTint : "transparent"
            }
        }
    }
}
