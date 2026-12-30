import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Shapes as Shapes
import "../ui/Luma" as Luma

Window {
    id: panel
    required property var bridge
    required property Component searchComponent
    readonly property Item systemAnchor: systemButton
    readonly property Item desktopTitleAnchor: desktopTitle
    readonly property int clockIndex: 15
    readonly property int desktopTitleIndex: 14
    readonly property Item fileAnchor: fileButton
    readonly property Item viewAnchor: viewButton
    readonly property int viewIndex: 16
    readonly property int batteryIndex: 17
    readonly property int networkIndex: 18
    readonly property Item goAnchor: goButton
    readonly property Item spacesAnchor: desktopButton
    readonly property Item windowAnchor: windowButton
    readonly property var activeCatalogPopup: desktopMenu?.visible && !desktopMenu.workspacePage ? desktopMenu : null
    readonly property int goIndex: 13
    readonly property int fileIndex: 12
    readonly property int systemIndex: 11
    readonly property Item searchAnchor: searchButton.visible ? searchButton : desktopButton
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
    // A white overlay defeats the compositor brightness cap on pale scenes.
    // Use separate shades so a matching wallpaper cannot hide both states.
    // A popup grab can leave a sibling's last hover latched.
    readonly property color hoverTint: headerMenuOpen || keyboardHint ? "transparent" : glass ? "#803b414b" : theme.tokens.colors.panel
    readonly property color selectedTint: glass ? "#d85c6470" : theme.tokens.colors.selection
    readonly property int headerSize: width >= 1024 ? theme.tokens.font.control : theme.tokens.font.body
    readonly property bool compactHeaders: width < 480
    readonly property bool iconHeaders: width < 400
    // Keep room for the status strip while the clock uses its time-only form.
    readonly property bool inlineMenus: width >= 600
    readonly property bool compactDesktop: !inlineMenus && !bridge.menuInfo.window
    // Below the inline app-menu breakpoint, measure the desktop pair
    // independently. Layout-assigned widths would feed back into visibility.
    readonly property int titleWidth: Math.ceil(desktopTitle.contentItem.implicitWidth)
    readonly property bool desktopMenusFit: inlineMenus || compactMenuSpace >= 0
    readonly property int compactMenuSpace: {
        if (inlineMenus || statusLabel.visible) return -1
        const labels = panel.titleWidth + rootWidth(fileButton.text) + rootWidth(goButton.text)
            + (iconHeaders ? desktopButton.Layout.preferredWidth + windowButton.Layout.preferredWidth
                           : desktopButton.implicitWidth + windowButton.implicitWidth)
        const status = controlButton.Layout.preferredWidth + notificationButton.Layout.preferredWidth
            + timeLabel.Layout.preferredWidth
        return width - headerRow.anchors.leftMargin - systemButton.symbolWidth
            - labels - status - 2 * headerRow.spacing
    }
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
    // A late export can arrive between aiming at a heading and pressing it.
    // Keep that window's layout through the grab, then reveal the new roots.
    property string pendingHeaderWindow: ""
    property var windowPressSample: ({})
    readonly property bool aimingAtWorkspace: desktopButton.hovered || windowButton.hovered
        || desktopButton.down || windowButton.down
        || desktopButton.visualFocus || windowButton.visualFocus
    function holdWorkspaceHeaders() {
        // An export can be live while the user still sees the previous row.
        // Only defer it for the same window and output geometry.
        const target = bridge.menuInfo.window || ""
        if (!bridge.gtkMenu.entries.length || (workspacePressed
                && swappedHeader.window === target
                && swappedHeader.panelWidth === width && !swappedHeader.exported))
            pendingHeaderWindow = target
    }
    // Hover can return during dismissal. Only a fresh press should defer
    // an export that is already live but has not reached the display.
    onWorkspacePressedChanged: if (workspacePressed) holdWorkspaceHeaders()
    readonly property bool workspacePressed: desktopButton.down || windowButton.down
    onAimingAtWorkspaceChanged: {
        if (aimingAtWorkspace) holdWorkspaceHeaders()
        else Qt.callLater(function() {
            if (!aimingAtWorkspace && !desktopMenuOpen) pendingHeaderWindow = ""
        })
    }
    onDesktopMenuOpenChanged: {
        if (desktopMenuOpen) holdWorkspaceHeaders()
        else {
            pendingHeaderWindow = ""
            desktopButton.dismissParkedHint()
            windowButton.dismissParkedHint()
        }
    }
    readonly property bool desktopMenuOpen: !!desktopMenu?.visible && desktopMenu.workspacePage
    readonly property var menuHeaders: [desktopButton, windowButton, controlButton, notificationButton, appMenuButton, searchButton, systemButton, desktopTitle, fileButton, viewButton, goButton]
    readonly property Item hoveredHeader: timeLabel.hovered && !timeLabel.hintDismissed ? timeLabel
        : batteryButton.visible && batteryButton.hovered && !batteryButton.hintDismissed ? batteryButton
        : networkButton.visible && networkButton.hovered && !networkButton.hintDismissed ? networkButton
        : currentAppHover.hovered && currentApp.visible && currentApp.truncated ? currentApp
        : appMenuButton.namedHeader && appMenuButton.hovered && !appMenuButton.hintDismissed
            && appMenuButton.contentItem.truncated ? appMenuButton
        : startupHover.hovered && statusLabel.visible && statusLabel.truncated ? statusLabel
        : menuHeaders.find(button => button.showIcon && button.hovered && !button.hintDismissed) ?? null
    // Re-entering the same header can preserve the window activation
    // focus reason. Explicit keyboard navigation still needs a highlight.
    readonly property bool desktopKeyboardFocus: desktopButton.visualFocus
        || (keyboardHint && active && desktopButton.activeFocus)
    readonly property Item focusedHeader: desktopButton.showIcon && desktopKeyboardFocus ? desktopButton
        : timeLabel.visualFocus ? timeLabel
        : batteryButton.visualFocus ? batteryButton : networkButton.visualFocus ? networkButton
        : appMenuButton.namedHeader && appMenuButton.visualFocus && appMenuButton.contentItem.truncated ? appMenuButton
        : menuHeaders.find(button => button.showIcon && button.visualFocus) ?? null
    readonly property bool headerMenuOpen: desktopMenuOpen || notificationCenterOpen || (searchPopup?.visible ?? false) || !!activeCatalogPopup
        || (controlCenter?.visible ?? false) || (appMenu?.visible ?? false)
    property bool hoverHintReady: false
    // A parked pointer must not override a subsequent keyboard selection.
    property bool keyboardHint: false
    // Escape can return focus to the app after the pointer has taken
    // over from keyboard navigation. Retire the visible hint as well.
    onActiveChanged: if (!active && !headerMenuOpen && hoveredHeader) keyboardHint = true
    HoverHandler {
        id: panelPointer
        // Focus changes can deliver a synthetic hover at the same coordinates.
        readonly property point position: point.position
        onPositionChanged: panel.keyboardHint = false
        // Re-entering at the same coordinates delivers no position change.
        onHoveredChanged: if (!hovered && !panel.active && !panel.headerMenuOpen)
            panel.keyboardHint = false
    }
    readonly property Item hintHeader: {
        if (!visible || headerMenuOpen || timeLabel.down || batteryButton.down || networkButton.down
                || menuHeaders.some(button => button.down)) return null
        // Returning keyboard focus to an app is not new pointer input.
        // Leave the parked header quiet until the pointer moves.
        if (keyboardHint) return active ? focusedHeader : null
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
            readonly property bool textHint: panel.hintHeader === statusLabel || panel.hintHeader === currentApp
                || panel.hintHeader === appMenuButton
            // Match the opaque hint's five-pixel margin even when the
            // compositor draws the shadow outside the glass window.
            readonly property int edgeInset: textHint ? 6 : Math.max(0, 5 - face.shadowInset)
            width: Math.min(panel.width - 2 * edgeInset, textHint ? 340 : Infinity, Math.ceil(label.implicitWidth) + 2 * (gap + face.shadowInset))
            height: label.implicitHeight + 2 * theme.tokens.space.sm + tipHeight + face.shadowInset
            readonly property int gap: theme.tokens.space.lg
            readonly property int tipHeight: width - 2 * face.shadowInset < 40 ? 0 : 6
            readonly property real buttonCenter: {
                const button = panel.hintHeader
                if (!button) return 0
                // The clock reserves the widest date and extends its hit area to the screen edge.
                if (button === timeLabel)
                    return button.mapToItem(panel.contentItem, button.width - button.rightPadding - timeLabel.textSpan / 2, 0).x
                return button.mapToItem(panel.contentItem, button.width / 2, 0).x
            }
            readonly property int tipCenter: Math.round(Math.max(18 + face.shadowInset, Math.min(width - 18 - face.shadowInset,
                buttonCenter - anchorPosition.x)))
            readonly property point anchorPosition: {
                const button = panel.hintHeader
                if (!button) return Qt.point(0, panel.height)
                const center = buttonCenter
                return Qt.point(Math.round(Math.max(edgeInset, Math.min(center - width / 2, panel.width - width - edgeInset))),
                                panel.height + theme.tokens.space.xxs)
            }
            function snapshot() {
                return visible ? {text: label.text, x: anchorPosition.x, y: anchorPosition.y,
                                  width: width, height: height, focused: active,
                                  lines: label.lineCount, truncated: label.truncated} : {}
            }
            PopupBackdrop {
                id: face
                appearance: theme
                hintSurface: true
                compositorShadow: face.glass
                anchors.fill: parent
                anchors.margins: shadowInset
                anchors.topMargin: hint.tipHeight
                Item {
                    visible: hint.tipHeight > 0
                    clip: true
                    width: 14
                    height: hint.tipHeight + (face.glass ? 2 : 1)
                    x: hint.tipCenter - face.shadowInset - width / 2
                    y: -hint.tipHeight
                    PopupBackdrop.HintTip {
                        faceSurface: face
                        x: parent.width / 2 - width / 2
                        y: hint.tipHeight + 1 - height / 2
                    }
                    Rectangle {
                        visible: face.glass
                        width: 10
                        height: 1
                        anchors.horizontalCenter: parent.horizontalCenter
                        anchors.bottom: parent.bottom
                        color: theme.scheme === "dark" ? "#33000000" : "#1b000000"
                    }
                }
            }
            Text {
                id: label
                anchors.fill: face
                anchors.leftMargin: hint.gap; anchors.rightMargin: hint.gap
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
                wrapMode: hint.textHint ? Text.Wrap : Text.NoWrap
                maximumLineCount: hint.textHint ? 4 : 1
                text: hint.textHint ? (panel.hintHeader?.text ?? "")
                    : panel.hintHeader === timeLabel ? clock.fullDate
                    : panel.hintHeader === networkButton ? networkButton.hintText
                    : panel.hintHeader === batteryButton ? batteryButton.hintText
                    : panel.hintHeader?.Accessible.name ?? ""
                onTextChanged: if (hint.visible) Qt.callLater(panel.record)
                textFormat: Text.PlainText
                font.pixelSize: theme.tokens.font.small
                color: theme.tokens.colors.text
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
    readonly property string clockText: clock.text
    PanelClock {
        id: clock
        displayFont: clockFace.font
        compact: panel.width < 720
        dateTimeBudget: Math.max(150, Math.floor(panel.width / 5))
        compactBudget: panel.compactHeaders ? 0 : 96
        running: panel.visible
    }
    // Detach status sheets from the selected capsule. Short desktops
    // need the full height for the calendar and the device picker.
    readonly property int statusPopupGap: bridge.outputHeight >= 600 ? theme.tokens.space.sm : 0
    function statusPopupPosition(popupWidth) {
        return Qt.point(Math.max(0, width - timeLabel.rightPadding - popupWidth), height + statusPopupGap)
    }
    function popupBottom(left, popupWidth) {
        const dock = bridge.dockGeometry
        const overlapsDock = bridge.dockPosition === "bottom" && dock.visible
            && left < dock.x + dock.width && left + popupWidth > dock.x
        return overlapsDock ? Math.min(bridge.outputHeight, dock.y) : bridge.outputHeight
    }
    // Keep the delegates stable while the exporter refreshes action states.
    readonly property var exportedRoots: bridge.gtkMenu.entries
        .map((row, index) => ({row, index})).filter(entry => entry.row.kind === "submenu" && entry.row.label)
    // Use intrinsic widths, never the positions assigned by RowLayout. This
    // keeps the visible prefix stable when the spacer absorbs unused width.
    FontMetrics { id: menuMetrics; font: desktopButton.font }
    function naturalRootWidth(label) {
        return Math.ceil(menuMetrics.advanceWidth(label)
            + desktopButton.leftPadding + desktopButton.rightPadding)
    }
    function rootWidth(label) { return Math.min(100, naturalRootWidth(label)) }
    readonly property int inlineMenuSpace: {
        const gap = headerRow.spacing
        const status = (searchButton.visible ? searchButton.Layout.preferredWidth : 0)
            + controlButton.Layout.preferredWidth
            + notificationButton.Layout.preferredWidth + timeLabel.Layout.preferredWidth
            + (batteryButton.visible ? batteryButton.Layout.preferredWidth : 0)
            + (networkButton.visible ? networkButton.Layout.preferredWidth : 0)
        const leading = headerRow.anchors.leftMargin + systemButton.symbolWidth
            + desktopButton.implicitWidth + windowButton.implicitWidth
        const startup = statusLabel.visible
            ? Math.min(statusLabel.implicitWidth, statusLabel.Layout.maximumWidth) + gap : 0
        return width - leading - status - startup - 3 * gap
    }
    readonly property int rootLimit: rootWidths.length
    readonly property var rootWidths: {
        if (compactHeaders || !appMenuButton.namedHeader) return []
        let available = inlineMenuSpace - Math.min(appMenuButton.implicitWidth, appMenuButton.Layout.maximumWidth)
        const count = Math.min(5, exportedRoots.length)
        const widths = []
        const extra = []
        for (let i = 0; i < count; ++i) {
            const natural = naturalRootWidth(exportedRoots[i].row.label)
            const reserved = Math.min(100, natural)
            if (available < reserved) break
            widths.push(reserved)
            available -= reserved
            if (natural > reserved) extra.push({index: i, need: natural - reserved})
        }
        // Preserve the visible prefix on narrow panels. Satisfy short
        // labels first so unused shares go to longer titles.
        extra.sort((a, b) => a.need - b.need)
        for (let i = 0; i < extra.length; ++i) {
            const add = Math.min(extra[i].need, Math.floor(available / (extra.length - i)))
            widths[extra[i].index] += add
            available -= add
        }
        return widths
    }
    function headerAt(index) {
        if (index === batteryIndex) return batteryButton
        if (index === networkIndex) return networkButton
        if (index === clockIndex) return timeLabel
        if (index === desktopTitleIndex) return desktopTitle
        if (index === systemIndex) return systemButton
        if (index === viewIndex) return viewButton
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
            visible.push({label: button.text, x: pos.x, y: pos.y, width: button.width, height: button.height,
                label_fits: !button.contentItem.truncated})
        }
        return visible
    }
    property int selectedMenu: 0
    function focusHeader(index, reason) {
        keyboardHint = true
        selectedMenu = index
        headerAt(index).forceActiveFocus(reason)
        record()
    }
    function stepCatalogHeader(menu, direction) {
        const headers = [systemButton, desktopTitle, fileButton, viewButton, goButton, desktopButton, windowButton]
            .filter(header => header.visible && header.enabled)
        const index = headers.indexOf(menu.currentHeader)
        if (index >= 0)
            menu.selectCatalogHeader(headers[(index + direction + headers.length) % headers.length])
    }
    function selectMenu(direction) {
        const order = desktopMenuOpen ? [0, 1] : [systemIndex, desktopTitleIndex, fileIndex, viewIndex, goIndex, 4, 6, 7, 8, 9, 10, 0, 1, batteryIndex, networkIndex, 5, 3, 2, clockIndex]
            .filter(i => headerAt(i)?.visible && headerAt(i).enabled)
        const next = order[(order.indexOf(selectedMenu) + direction + order.length) % order.length]
        if (desktopMenuOpen) {
            // The system menu remains reachable with an application in
            // front, even when the desktop's File menu is hidden.
            if (systemButton.visible && !desktopMenu.editingName) {
                stepCatalogHeader(desktopMenu, direction)
                return
            }
            selectedMenu = next
            desktopMenu.alternatePage = selectedMenu === 1
            record()
        } else focusHeader(next, direction < 0 ? Qt.BacktabFocusReason : Qt.TabFocusReason)
    }
    function restoreAvailableHeader() {
        if (!bridge.panelRootFocused(panel)) return
        // Closing a native popup can return focus after its header disappeared.
        if (selectedMenu === viewIndex && !viewButton.visible)
            focusHeader(goButton.visible ? goIndex : 0, Qt.TabFocusReason)
        else if ((selectedMenu === batteryIndex || selectedMenu === networkIndex) && !headerAt(selectedMenu).visible)
            focusHeader(networkButton.visible ? networkIndex : searchButton.visible ? 5 : 3, Qt.TabFocusReason)
        else if (selectedMenu === 5 && !searchButton.visible)
            focusHeader(3, Qt.TabFocusReason)
        else if (selectedMenu === 4 && !appMenuButton.visible)
            focusHeader(2, Qt.BacktabFocusReason)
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
        desktopMenuLoader.asynchronous = false
        desktopMenuLoader.active = true
        const menu = desktopMenu
        if (menu && !menu.visible) menu.prepareHeader(headerAt(index))
        return menu
    }
    function record() {
        const title = appMenuButton.namedHeader ? appMenuButton.contentItem : desktopTitle.visible ? desktopTitle.contentItem : currentApp
        const app = title.mapToItem(panel.contentItem, title === currentApp ? currentApp.leftPadding : 0, 0)
        const clockPoint = timeLabel.mapToItem(panel.contentItem, 0, 0)
        bridge.recordTopPanel({width: width, height: height, name: currentApp.text,
            window: bridge.menuInfo.window, truncated: title.truncated, clock: clockText, clock_date: clock.fullDate, compact: width < 720,
            header_hint: hintLoader.item?.snapshot() ?? {},
            application_geometry: {x: app.x, width: title === currentApp ? Math.max(0, title.width - 2 * currentApp.leftPadding) : title.width},
            network: {visible: networkButton.visible, focused: networkButton.activeFocus, kind: networkButton.kind, strength: networkButton.strength,
                x: networkButton.x + networkButton.parent.x, width: networkButton.width},
            battery: {visible: batteryButton.visible, focused: batteryButton.activeFocus, percentage: batteryButton.supply.percentage ?? -1,
                x: batteryButton.x + batteryButton.parent.x, width: batteryButton.width},
            clock_geometry: {x: clockPoint.x, y: clockPoint.y, width: timeLabel.width - timeLabel.rightPadding, height: timeLabel.height, focused: timeLabel.activeFocus},
            startup_feedback: {visible: statusLabel.reportingStartup && statusLabel.visible,
                text: statusLabel.reportingStartup ? statusLabel.text : "", truncated: statusLabel.truncated,
                x: statusLabel.mapToItem(panel.contentItem, 0, 0).x, width: statusLabel.width},
            active: active, native_focused: bridge.panelRootFocused(panel), desktop_focused: desktopButton.activeFocus, window_focused: windowButton.activeFocus,
            selected_menu: selectedMenu === batteryIndex ? "battery" : selectedMenu === networkIndex ? "network"
                : selectedMenu === clockIndex ? "clock" : selectedMenu === desktopTitleIndex ? "desktop" : selectedMenu === viewIndex ? "view" : selectedMenu === goIndex ? "go" : selectedMenu === fileIndex ? "file" : selectedMenu === systemIndex ? "system" : selectedMenu >= 6 ? "exported-" + (selectedMenu - 6) : ["desktops", "window", "controls", "notifications", "application", "search"][selectedMenu], input_transparent: (flags & Qt.WindowTransparentForInput) !== 0,
            application_menu: {headers: rootGeometry(), visible: appMenuButton.visible, label: appMenuButton.text, instantiated: !!appMenu, opened: appMenu?.visible ?? false,
                focused: appMenu ? bridge.windowMenuFocused(appMenu) : false,
                opening: appMenu ? bridge.windowMenuOpening(appMenu) : "", window: bridge.gtkMenu.window,
                entries: bridge.gtkMenu.entries, depth: appMenu?.depth ?? 0, title: appMenu?.page.title ?? "",
                preview_releases: appMenu?.previewReleases ?? 0,
                preparing: appMenu?.preparing ?? false, loading: appMenu?.showLoading ?? false,
                selection: appMenu?.selection ?? -1,
                label_fits: appMenuButton.availableWidth >= appMenuButton.contentItem.implicitWidth,
                button: {x: appMenuButton.x + appMenuButton.parent.x,
                    y: appMenuButton.y + appMenuButton.parent.y, width: appMenuButton.width, height: appMenuButton.height}},
            desktop_button: {x: desktopButton.x + desktopButton.parent.x, y: desktopButton.y + desktopButton.parent.y, width: desktopButton.width, height: desktopButton.height},
            swapped_header: swappedHeader,
            window_button: {press: windowPressSample, hovered: windowButton.hovered, x: windowButton.x + windowButton.parent.x, y: windowButton.y + windowButton.parent.y, width: windowButton.width, height: windowButton.height},
            notification_button: {x: notificationButton.x + notificationButton.parent.x, y: notificationButton.y + notificationButton.parent.y,
                width: notificationButton.width, height: notificationButton.height, focused: notificationButton.activeFocus},
            notification_center: {instantiated: !!notificationCenter, visible: notificationCenterOpen,
                native_focused: notificationCenter ? bridge.windowMenuFocused(notificationCenter) : false,
                opening: notificationCenter ? bridge.windowMenuOpening(notificationCenter) : "",
                labels: notificationCenter?.headerLabels ?? [],
                quiet: notifications.doNotDisturb, count: notificationCenter?.recentCount ?? 0,
                fold_animations: notificationCenter?.foldAnimations ?? 0,
                quiet_until_ms: notifications.quietUntilMs,
                search_open: notificationCenter?.searchOpen ?? false,
                x: notificationCenter?.parentPosition.x ?? 0, y: notificationCenter?.parentPosition.y ?? panel.height},
            view_button: {visible: viewButton.visible, x: viewButton.x + viewButton.parent.x,
                y: viewButton.y + viewButton.parent.y, width: viewButton.width, height: viewButton.height},
            go_button: {visible: goButton.visible, x: goButton.x + goButton.parent.x,
                y: goButton.y + goButton.parent.y, width: goButton.width, height: goButton.height},
            desktop_title: {visible: desktopTitle.visible, x: desktopTitle.x + desktopTitle.parent.x,
                y: desktopTitle.y + desktopTitle.parent.y, width: desktopTitle.width, height: desktopTitle.height},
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
                labels: controlCenter?.mainLabels ?? [],
                lock_button: controlCenter ? controlCenter.lockGeometry() : null,
                clipboard: controlCenter ? controlCenter.clipboardGeometry() : {}},
            menu: {instantiated: !!desktopMenu, window_grid: desktopMenu?.alternateInstantiated ?? false,
                window_commands: desktopMenu?.windowCommandCount ?? 0,
                pointer_gesture: desktopMenu?.pointerGestureActive ?? false,
                pointer_release: desktopMenu?.lastPointerRelease ?? {}, page: desktopMenu?.alternatePage ? "window" : "desktops",
                window: desktopMenu?.originalWindow ?? "", visible: desktopMenuOpen,
                native_focused: desktopMenu ? bridge.windowMenuFocused(desktopMenu) : false,
                opening: desktopMenu ? bridge.launchMenuOpening(desktopMenu) : "",
                actions: desktopMenu ? desktopMenu.workspaceSnapshot(panel.contentItem) : [],
                focused_action: desktopMenu?.focusedAction ?? ""}})
    }
    // Menu exports notify observers before RowLayout has positioned the new roots.
    // Keep the last swap sample separate from the live input diagnostics.
    property var swappedHeader: ({})
    onFrameSwapped: {
        swappedHeader = {panelWidth: width, window: bridge.menuInfo.window, exported: appMenuButton.visible,
                         x: windowButton.x + windowButton.parent.x, width: windowButton.width}
        record()
    }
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
        // Mapping a keyboard popup can restore hover beneath a stationary
        // pointer. Switch pages only on motion routed to this popup.
        function onPopupPointerMoved(popup, x, y, held) {
            if (popup && popup === panel.appMenu && popup.directRoot && !held) {
                for (let i = 0; i < panel.rootLimit; ++i) {
                    const button = exportedButtons.itemAt(i)
                    if (button?.visible && button.enabled && button.contains(button.mapFromGlobal(x, y))) {
                        popup.followButton(button)
                        return
                    }
                }
            }
            if (popup && popup === desktopMenu && !held && !popup.editingName) {
                for (const header of [systemButton, desktopTitle, fileButton, viewButton, goButton, desktopButton, windowButton]) {
                    if (header.visible && header.contains(header.mapFromGlobal(x, y))) {
                        popup.selectCatalogHeader(header, true)
                        return
                    }
                }
                popup.pointAtCatalogRow(x, y)
            }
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
        function onPanelPointerEntered(root) {
            // Keyboard focus can synthesize a hover at the last panel
            // coordinates. A real entry there need not change QML hover.
            if (root !== panel || panel.active || panel.headerMenuOpen || !panel.keyboardHint) return
            panel.keyboardHint = false
            for (const button of [batteryButton, networkButton, controlButton])
                button.hintDismissed = false
        }
        function onPanelRootEntered(root) {
            if (root === panel) panel.focusHeader(0, Qt.TabFocusReason)
        }
    }
    Rectangle { visible: !panel.glass; anchors.bottom: parent.bottom; width: parent.width; height: 1; color: theme.tokens.colors.border }
    // Keep the full panel height clickable, including the top screen edge.
    component HeaderHighlight: Item {
        id: highlight
        required property color color
        property real leadingInset: 0
        property real trailingInset: 0
        // Give pointer exit a short release, but never trail the active menu
        // or delay feedback for a new hover, press or keyboard selection.
        readonly property bool pointerOver: color.a > 0 && color === panel.hoverTint
        // On a remote display a fading header can force both edges of
        // the desktop to be exported throughout a Dock sweep. Keep easing
        // between headers, but clear the tint when leaving the whole bar.
        readonly property bool directExit: panel.bridge.headlessPreview
            && !panelPointer.hovered
        onDirectExitChanged: if (directExit && release.running) {
            release.stop()
            hoverLevel = 0
        }
        property real hoverLevel: 0
        onPointerOverChanged: {
            release.stop()
            if (!pointerOver && !directExit && panel.glass && !theme.reduceMotion
                    && color.a === 0 && panel.hoverTint.a > 0)
                release.start()
            else
                hoverLevel = pointerOver ? 1 : 0
        }
        NumberAnimation on hoverLevel {
            id: release
            running: false
            to: 0
            duration: 100
            easing.type: Easing.OutQuad
        }
        Rectangle {
            anchors.fill: parent
            anchors.topMargin: 2
            anchors.bottomMargin: 2
            anchors.leftMargin: parent.leadingInset
            anchors.rightMargin: parent.trailingInset
            radius: panel.glass ? Math.min(width, height) / 2
                : theme.highContrast ? theme.tokens.radius.medium : theme.tokens.radius.control
            id: headerFace
            opacity: highlight.color.a > 0 ? 1 : highlight.hoverLevel
            color: highlight.color.a > 0 || opacity === 0 ? highlight.color : panel.hoverTint
            // Limit the reflection to the edges, outside the text baseline.
            gradient: panel.glass && !theme.highContrast && color.a > 0 ? reflection : null
            Gradient {
                id: reflection
                GradientStop { position: 0; color: Qt.lighter(headerFace.color, 1.24) }
                GradientStop { position: 0.14; color: headerFace.color }
                GradientStop { position: 0.72; color: headerFace.color }
                GradientStop { position: 1; color: Qt.darker(headerFace.color, 1.24) }
            }
            border.width: (theme.highContrast || panel.glass) && color.a > 0 ? 1 : 0
            border.color: !panel.glass ? panel.foreground
                : parent.color === panel.selectedTint ? "#60ffffff" : "#29ffffff"
        }
    }
    // Keep the same baseline and contrast before and after an app exports its menus.
    readonly property color glyphShadow: "#60000b1c"
    component StatusHeader: MenuHeader {
        id: status
        required property int menuIndex
        required property string destination
        Layout.leftMargin: 0
        Layout.rightMargin: -parent.spacing
        focusPolicy: Qt.TabFocus
        hoverEnabled: true
        leftPadding: 0
        rightPadding: 0
        PopupTrigger { id: trigger; bridge: panel.bridge }
        onPressed: trigger.begin()
        onCanceled: trigger.cancel()
        onClicked: controlButton.openControls(trigger, destination)
        Accessible.onPressAction: { trigger.cancel(); controlButton.ensurePopup()?.openAccessible(destination) }
        onOpenFromKeyboard: controlButton.ensurePopup()?.openKey(destination)
        onActiveFocusChanged: {
            if (activeFocus) panel.selectedMenu = menuIndex
            else trigger.cancel()
            panel.record()
        }
        onVisibleChanged: {
            if (!visible) {
                trigger.cancel()
                if (panel.selectedMenu === menuIndex) Qt.callLater(panel.restoreAvailableHeader)
            }
            Qt.callLater(panel.record)
        }
        Keys.onLeftPressed: panel.selectMenu(-1)
        Keys.onRightPressed: panel.selectMenu(1)
        Keys.onTabPressed: panel.selectMenu(1)
        Keys.onBacktabPressed: panel.selectMenu(-1)
    }
    component PanelLabel: Label {
        style: panel.glass && enabled ? Text.Raised : Text.Normal
        styleColor: panel.glyphShadow
        textFormat: Text.PlainText
        verticalAlignment: Text.AlignVCenter
        color: panel.foreground
    }
    component MenuHeader: ToolButton {
        id: header
        property bool hintDismissed: false
        onHoveredChanged: if (!hovered) hintDismissed = false
        // A minute tick updates the same clock under a parked pointer.
        onTextChanged: if (header !== timeLabel) hintDismissed = false
        function dismissParkedHint() {
            // The native popup may still own pointer focus while closing.
            const pos = panel.bridge.popupCursorPosition()
            hintDismissed = contains(mapFromGlobal(pos.x, pos.y))
        }
        property string compactIcon: ""
        signal openFromKeyboard()
        PopupTrigger { id: directSearch; bridge: panel.bridge }
        onActiveFocusChanged: if (!activeFocus) directSearch.cancel()
        Keys.onPressed: event => {
            if (event.key === Qt.Key_Space && event.modifiers === Qt.MetaModifier) {
                event.accepted = true
                if (!event.isAutoRepeat) directSearch.begin()
                return
            }
            if ((event.key === Qt.Key_Home || event.key === Qt.Key_End)
                    && !(event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) {
                event.accepted = true
                const first = event.key === Qt.Key_Home
                panel.focusHeader(first ? (appMenuButton.visible ? 4 : systemButton.visible ? panel.systemIndex : 0) : panel.clockIndex,
                    first ? Qt.BacktabFocusReason : Qt.TabFocusReason)
                return
            }
            if (event.key !== Qt.Key_Down && event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter)
                return
            event.accepted = true
            if (!event.isAutoRepeat) header.openFromKeyboard()
        }
        Keys.onReleased: event => {
            if (event.key !== Qt.Key_Space || !directSearch.handle.length) return
            event.accepted = true
            if (event.isAutoRepeat) return
            const popup = searchButton.ensurePopup()
            if (popup && header.activeFocus && panel.bridge.panelRootFocused(panel))
                popup.openPair(directSearch.take(), panel.bridge.capturePopupInput(), "")
            else directSearch.cancel()
        }
        readonly property bool statusIcon: compactIcon === "search" || compactIcon === "controls" || compactIcon === "notifications"
        readonly property bool showIcon: statusIcon || (panel.iconHeaders && compactIcon.length > 0)
        contentItem: PanelLabel {
            text: header.text
            font: header.font
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
        }
        palette.buttonText: panel.foreground
        palette.windowText: panel.foreground
        font.pixelSize: panel.headerSize
        Layout.fillHeight: true
        Layout.maximumHeight: panel.height
        // Keep the status strip contiguous all the way to the clock.
        // Split the gap between adjacent menus without moving their labels.
        readonly property real extension: statusIcon ? 0 : parent.spacing / 2
        Layout.preferredWidth: statusIcon && !panel.compactHeaders ? 32 : showIcon ? 28 + 2 * extension : -1
        Layout.leftMargin: -extension
        Layout.rightMargin: statusIcon ? -parent.spacing : -extension
        leftPadding: (panel.compactHeaders ? theme.tokens.space.xxs
            : panel.compactDesktop ? theme.tokens.space.xs : theme.tokens.space.sm) + extension
        rightPadding: leftPadding
        Loader {
            anchors.centerIn: parent
            active: header.showIcon
            sourceComponent: HeaderSymbol { glyph: header.compactIcon }
        }
    }
    // Keep the status strip in the same scene-graph update as the clock.
    component HeaderSymbol: Item {
        id: mark
        required property string glyph
        width: 18
        height: 18
        HeaderInk {
            visible: panel.glass
            y: 1
            glyph: mark.glyph
            ink: panel.glyphShadow
        }
        HeaderInk { glyph: mark.glyph; ink: panel.foreground }
    }
    component HeaderInk: Shapes.Shape {
        required property color ink
        required property string glyph
        width: 18
        height: 18
        Accessible.ignored: true
        id: symbol
        readonly property bool bell: glyph === "notifications"
        readonly property bool quiet: bell && notifications.doNotDisturb
        readonly property bool controls: glyph === "controls"
        Shapes.ShapePath {
            strokeColor: symbol.quiet ? "transparent" : symbol.ink
            strokeWidth: symbol.bell ? 1.7 : glyph === "search" ? 1.65 : 1.4
            capStyle: Shapes.ShapePath.RoundCap
            joinStyle: Shapes.ShapePath.RoundJoin
            fillColor: symbol.bell && (symbol.quiet || notifications.hasNotices) ? symbol.ink : "transparent"
            PathSvg {
                path: {
                    switch (glyph) {
                    case "search":
                        return "M12.6 7.5 A5.1 5.1 0 1 1 2.4 7.5 A5.1 5.1 0 1 1 12.6 7.5 Z M11.4 11.4 L15.5 15.5"
                    case "notifications":
                        return symbol.quiet
                            ? "M8 1.5 C-1 3 0 16.5 9 16.5 C12.5 16.5 15.5 14 16.5 10.5 C10.5 13 5.5 7.5 8 1.5 Z"
                            : "M3 13 Q4.5 11 4.5 8 C4.5 1 13.5 1 13.5 8 Q13.5 11 15 13 Z M9 2.5 V1.5"
                    case "desktops":
                        return "M2.5 3.5 H7.5 V7.5 H2.5 Z M10.5 3.5 H15.5 V7.5 H10.5 Z M2.5 10.5 H7.5 V14.5 H2.5 Z M10.5 10.5 H15.5 V14.5 H10.5 Z"
                    case "windows":
                        return "M2.5 6.5 H12.5 V14.5 H2.5 Z M5.5 4 H15.5 V11.5"
                    default: return ""
                    }
                }
            }
        }
        Shapes.ShapePath {
            strokeWidth: -1
            fillColor: symbol.ink
            fillRule: Shapes.ShapePath.OddEvenFill
            PathSvg {
                // Draw both switches on the same 16 × 7 grid. The lower
                // thumb needs a clear gap all around it even at 1×.
                path: symbol.controls
                    ? "M4.5 1 H13.5 A3.5 3.5 0 0 1 13.5 8 H4.5 A3.5 3.5 0 0 1 4.5 1 Z"
                      + " M6.6 4.5 A2.1 2.1 0 1 1 2.4 4.5 A2.1 2.1 0 1 1 6.6 4.5 Z"
                      + " M4.5 10 H13.5 A3.5 3.5 0 0 1 13.5 17 H4.5 A3.5 3.5 0 0 1 4.5 10 Z"
                      + " M4.5 11.25 H13.5 A2.25 2.25 0 0 1 13.5 15.75 H4.5 A2.25 2.25 0 0 1 4.5 11.25 Z"
                      + " M15 13.5 A1.5 1.5 0 1 1 12 13.5 A1.5 1.5 0 1 1 15 13.5 Z"
                    // A solid clapper keeps a flat top under the bell rim.
                    : symbol.bell && !symbol.quiet
                        ? "M7 15 H11 A2 2 0 0 1 7 15 Z"
                    : symbol.glyph === "luma"
                        ? "M9 1 C10.35 6.1 11.9 7.65 17 9 C11.9 10.35 10.35 11.9 9 17"
                          + " C7.65 11.9 6.1 10.35 1 9 C6.1 7.65 7.65 6.1 9 1 Z"
                        : ""
            }
        }
    }
    component CatalogHeader: MenuHeader {
        id: catalogHeader
        required property int menuIndex
        PopupTrigger { id: catalogPress; bridge: panel.bridge }
        function ensurePopup() {
            return panel.prepareMenu(menuIndex)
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
            if (panel.activeCatalogPopup?.currentHeader === catalogHeader) panel.activeCatalogPopup.close()
            if (catalogHeader === viewButton && panel.selectedMenu === panel.viewIndex)
                Qt.callLater(panel.restoreAvailableHeader)
            else if (panel.selectedMenu === catalogHeader.menuIndex && panel.bridge.panelRootFocused(panel))
                panel.focusHeader(0, Qt.TabFocusReason)
        }
        Keys.onLeftPressed: panel.selectMenu(-1)
        Keys.onRightPressed: panel.selectMenu(1)
        Keys.onTabPressed: panel.selectMenu(1)
        Keys.onBacktabPressed: panel.selectMenu(-1)
        onOpenFromKeyboard: ensurePopup()?.openKey()
        Accessible.onPressAction: { catalogPress.cancel(); ensurePopup()?.openAccessible() }
        background: HeaderHighlight {
            readonly property bool selected: panel.activeCatalogPopup
                ? panel.activeCatalogPopup.currentHeader === catalogHeader : catalogHeader.visualFocus && !panel.desktopMenuOpen
            color: catalogHeader.down || selected
                ? panel.selectedTint : catalogHeader.hovered ? panel.hoverTint : theme.tokens.colors.transparent
        }
    }
    RowLayout {
        id: headerRow
        anchors.fill: parent
        anchors.leftMargin: panel.iconHeaders ? theme.tokens.space.sm
            : panel.compactHeaders ? theme.tokens.space.md : theme.tokens.space.section
        anchors.rightMargin: 0
        // Keep View when compact symbols become text and status targets widen.
        spacing: panel.compactDesktop
            ? (panel.compactHeaders ? theme.tokens.space.xxs : theme.tokens.space.xs)
            : panel.iconHeaders ? theme.tokens.space.xxs
            : panel.compactHeaders ? theme.tokens.space.xs : theme.tokens.space.md
        CatalogHeader {
            id: systemButton
            menuIndex: panel.systemIndex
            visible: !panel.iconHeaders || fileButton.visible
            contentItem: Item {
                HeaderSymbol { anchors.centerIn: parent; glyph: "luma" }
            }
            padding: 0
            // Include the outer gutter in the hit target without shifting
            // the symbol, its highlight or the following menu titles.
            readonly property real symbolWidth: 24 + 2 * extension
            Layout.leftMargin: -headerRow.anchors.leftMargin
            leftPadding: headerRow.anchors.leftMargin - extension
            rightPadding: 0
            leftInset: leftPadding
            Layout.preferredWidth: symbolWidth + leftPadding
            Accessible.name: qsTr("Luma desktop actions")
        }
        PanelLabel {
            id: currentApp
            HoverHandler { id: currentAppHover }
            // Match the button content height to avoid rounding the text baseline twice.
            Layout.fillHeight: true
            font.pixelSize: panel.headerSize
            // Match the exported application button before GTK publishes its roots.
            leftPadding: panel.bridge.menuInfo.window && !panel.bridge.tileMessage
                ? appMenuButton.leftPadding - appMenuButton.extension : 0
            rightPadding: leftPadding
            visible: !appMenuButton.namedHeader && !desktopTitle.visible
            Layout.fillWidth: panel.compactHeaders && !fileButton.visible && !panel.bridge.menuInfo.window
            Layout.maximumWidth: panel.compactHeaders ? panel.width : Math.min(300, panel.width * 0.32)
            Layout.minimumWidth: 0
            text: panel.bridge.tileMessage || (panel.bridge.menuInfo.window ? panel.bridge.menuInfo.name : qsTr("Desktop"))
            elide: Text.ElideRight
            font.bold: true
            Accessible.name: panel.bridge.tileMessage || qsTr("Current application: %1").arg(text)
        }
        CatalogHeader {
            id: desktopTitle
            menuIndex: panel.desktopTitleIndex
            visible: fileButton.visible && !panel.bridge.tileMessage
            text: currentApp.text
            Accessible.name: qsTr("Desktop menu")
            // Use the same text origin and highlight gutters as the active application.
            Layout.preferredWidth: panel.titleWidth + leftPadding + rightPadding
            // Spend only the remaining compact space on the title gutters.
            leftPadding: panel.inlineMenus ? appMenuButton.leftPadding
                : extension + Math.max(0, Math.min(appMenuButton.leftPadding - extension,
                    Math.floor((panel.compactMenuSpace - (viewButton.visible ? panel.rootWidth(viewButton.text) : 0)) / 2)))
            rightPadding: leftPadding
            contentItem: PanelLabel {
                text: currentApp.text
                font: currentApp.font
                elide: Text.ElideRight
            }
        }
        MenuHeader {
            id: appMenuButton
            visible: panel.bridge.gtkMenu.entries.length > 0
                && (!panel.pendingHeaderWindow || panel.pendingHeaderWindow !== panel.bridge.menuInfo.window)
            onVisibleChanged: {
                if (!visible) {
                    appMenuPress.cancel()
                    Qt.callLater(panel.restoreAvailableHeader)
                }
            }
            readonly property bool namedHeader: visible
                && !panel.bridge.tileMessage && !!panel.bridge.menuInfo.name
            text: namedHeader ? panel.bridge.menuInfo.name : panel.compactHeaders ? qsTr("App") : qsTr("App Menu")
            Layout.minimumWidth: namedHeader ? 24 : implicitWidth
            // Yield space to the clock and status controls without stretching short names.
            Layout.fillWidth: namedHeader
            Layout.maximumWidth: namedHeader ? Math.min(Math.ceil(implicitWidth), panel.compactHeaders ? panel.width
                : Math.min(300, panel.width * 0.32)) : Infinity
            font.bold: namedHeader
            contentItem: PanelLabel {
                text: appMenuButton.text
                font: appMenuButton.font
                elide: Text.ElideRight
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
                        barHeight: panel.height
                        parent: appMenuButton
                        bridge: panel.bridge
                        bottomLimit: panel.popupBottom(parentPosition.x, width)
                        function followButton(button) {
                            const previous = directRoot
                            followHeader(button.target())
                            if (!visible || previous === directRoot) return
                            // The native popup retains keyboard input. Move the return
                            // focus within its parent so Escape lands on the last header.
                            panel.selectedMenu = 6 + button.index
                            button.forceActiveFocus(Qt.TabFocusReason)
                        }
                        onStepHeader: direction => {
                            const count = panel.rootLimit
                            const current = panel.exportedRoots.findIndex(entry => entry.index === directRoot.index)
                            if (current < 0) return
                            for (let step = 1; step < count; ++step) {
                                const slot = (current + direction * step + count) % count
                                const button = exportedButtons.itemAt(slot)
                                if (button?.visible && button.enabled) {
                                    followButton(button)
                                    return
                                }
                            }
                            if (direction < 0) back()
                        }
                        // The application name can localize after its first mapped frame.
                        // Keep an open menu attached to the same moving header.
                        readonly property real headerLeft: {
                            if (!directRoot) return appMenuButton.x + appMenuButton.parent.x
                            const slot = panel.exportedRoots.findIndex(entry => entry.index === directRoot.index)
                            const button = slot >= 0 ? exportedButtons.itemAt(slot) : null
                            return button?.visible ? button.x + button.parent.x : directRoot.left
                        }
                        parentPosition: Qt.point(Math.max(0, Math.min(panel.width - width, headerLeft)), panel.height)
                        onOpened: Qt.callLater(panel.record)
                        onClosed: {
                            appMenuButton.dismissParkedHint()
                            Qt.callLater(panel.record)
                        }
                        onDepthChanged: Qt.callLater(panel.record)
                        onPreviewReleasesChanged: Qt.callLater(panel.record)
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
                Layout.preferredWidth: panel.rootWidths[index] ?? 0
                Layout.maximumWidth: Layout.preferredWidth
                contentItem: PanelLabel {
                    text: rootButton.text
                    font: rootButton.font
                    elide: Text.ElideRight
                    color: rootButton.enabled ? panel.foreground
                        : panel.glass ? "#b3ffffff" : theme.tokens.colors.disabled
                }
                background: HeaderHighlight {
                    color: rootButton.down || (rootButton.activeFocus && !panel.headerMenuOpen)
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
                            panel.focusHeader(appMenuButton.visible ? 4 : 2, Qt.BacktabFocusReason)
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
            visible: panel.desktopMenusFit && !panel.bridge.menuInfo.window && !appMenuButton.visible
                && panel.bridge.directory.filesMenuAvailable
            Accessible.name: qsTr("File")
        }
        CatalogHeader {
            id: viewButton
            menuIndex: panel.viewIndex
            text: qsTr("View")
            visible: fileButton.visible && (panel.inlineMenus
                ? desktopTitle.Layout.preferredWidth + panel.rootWidth(fileButton.text) + panel.rootWidth(text)
                    + panel.rootWidth(goButton.text) <= panel.inlineMenuSpace
                : panel.compactMenuSpace >= panel.rootWidth(text))
            Accessible.name: text
        }
        CatalogHeader {
            id: goButton
            menuIndex: panel.goIndex
            text: qsTr("Go")
            visible: fileButton.visible
            Accessible.name: qsTr("Go")
        }
        MenuHeader {
            id: desktopButton
            compactIcon: "desktops"
            text: showIcon ? "" : qsTr("Spaces")
            hoverEnabled: true
            Accessible.name: qsTr("Desktops menu")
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
            background: HeaderHighlight { color: (desktopButton.down || (panel.desktopKeyboardFocus && !panel.headerMenuOpen) || (panel.desktopMenuOpen && !desktopMenu.alternatePage)) ? panel.selectedTint : desktopButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent }
            Loader {
                id: desktopMenuLoader
                active: false
                asynchronous: panel.bridge.headlessPreview
                // Incubate the shared header menu after the initial desktop
                // paints. An earlier click finishes loading synchronously.
                Timer {
                    interval: 1600
                    running: desktopMenuLoader.asynchronous && !desktopMenuLoader.active
                    onTriggered: desktopMenuLoader.active = true
                }
                sourceComponent: panel.searchComponent
            }
        }
        MenuHeader {
            id: windowButton
            compactIcon: "windows"
            text: showIcon ? "" : qsTr("Window")
            hoverEnabled: true
            Accessible.name: qsTr("Window menu")
            PopupTrigger { id: windowPress; bridge: panel.bridge }
            onPressed: {
                panel.windowPressSample = {window: panel.bridge.menuInfo.window, x: x + parent.x,
                    exported: appMenuButton.visible, presented: panel.swappedHeader}
                panel.pressMenu(1, windowButton, windowPress)
            }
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
                color: (windowButton.down || (windowButton.visualFocus && !panel.headerMenuOpen) || (panel.desktopMenuOpen && desktopMenu.alternatePage))
                    ? panel.selectedTint : windowButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
        }
        Item { Layout.fillWidth: true; visible: !panel.compactHeaders || fileButton.visible || !!panel.bridge.menuInfo.window }
        PanelLabel {
            id: statusLabel
            HoverHandler { id: startupHover }
            readonly property var startup: panel.bridge.startupFeedback
            readonly property bool reportingStartup: startup.count > 0
            visible: panel.width >= 480 && reportingStartup
            Layout.maximumWidth: reportingStartup ? Math.min(240, Math.floor(panel.width * 0.26)) : implicitWidth
            text: !reportingStartup ? qsTr("Desktop %1").arg(panel.bridge.menuInfo.desktop)
                : startup.count > 1 ? qsTr("Starting %1 apps…").arg(startup.count)
                : startup.name ? qsTr("Starting %1…").arg(startup.name) : qsTr("Starting an app…")
            elide: Text.ElideRight
            Accessible.focusable: false
            Accessible.role: reportingStartup ? Accessible.Notification : Accessible.StaticText
            onTextChanged: if (reportingStartup && visible) Accessible.announce(statusLabel.text, Accessible.Polite)
        }
        StatusHeader {
            id: batteryButton
            menuIndex: panel.batteryIndex
            destination: "power"
            readonly property var supply: panel.bridge.panelPower.view
            readonly property bool charging: supply.state === 1
            visible: panel.width >= 720 && supply.status === "ready" && supply.percentage >= 0
            Layout.preferredWidth: 34
            Accessible.name: (supply.ups ? qsTr("UPS %1%") : qsTr("Battery %1%")).arg(supply.percentage ?? 0)
            Accessible.description: charging ? qsTr("Charging") : supply.warning ? qsTr("Low power") : qsTr("Open Control Center")
            readonly property string hintText: Accessible.name + (charging || supply.warning ? " · " + Accessible.description : "")
            onSupplyChanged: Qt.callLater(panel.record)
            background: HeaderHighlight {
                color: batteryButton.down || batteryButton.visualFocus || panel.controlCenter?.powerOpen ? panel.selectedTint : batteryButton.hovered ? panel.hoverTint : "transparent"
            }
            component BatteryInk: BatterySymbol {
                anchors.centerIn: parent
                anchors.verticalCenterOffset: shadow ? 1 : 0
                level: batteryButton.supply
                contrast: theme.highContrast
                ink: shadow ? panel.glyphShadow : panel.foreground
            }
            BatteryInk { visible: panel.glass; shadow: true }
            BatteryInk {}
        }
        StatusHeader {
            id: networkButton
            menuIndex: panel.networkIndex
            destination: kind
            readonly property bool ownsPopup: visible && panel.controlCenter?.visible === true
                && panel.controlCenter.panelShortcut === kind
            readonly property bool unavailable: panel.controlCenter?.visible === true
                && panel.controlCenter.connection.status === "unavailable"
            readonly property string kind: unavailable ? "" : panel.bridge.panelNetwork.view.kind ?? ""
            readonly property int strength: panel.bridge.panelNetwork.view.strength ?? -1
            onStrengthChanged: Qt.callLater(panel.record)
            visible: panel.width >= 800 && kind !== ""
            Layout.preferredWidth: 32
            Accessible.name: kind === "wifi" ? qsTr("Wi-Fi connected") : qsTr("Ethernet connected")
            readonly property string hintText: kind !== "wifi" ? Accessible.name
                : strength >= 0 ? qsTr("Wi-Fi connected · Signal %1%").arg(strength)
                : qsTr("Wi-Fi connected · Signal unavailable")
            Accessible.description: kind === "wifi"
                ? (strength >= 0 ? qsTr("Wi-Fi Networks · Signal %1%").arg(strength) : qsTr("Wi-Fi Networks · Signal unavailable"))
                : qsTr("Open Control Center")
            onKindChanged: Qt.callLater(panel.record)
            background: HeaderHighlight {
                color: networkButton.down || networkButton.visualFocus || networkButton.ownsPopup ? panel.selectedTint : networkButton.hovered ? panel.hoverTint : "transparent"
            }
            NetworkSymbol {
                visible: panel.glass
                anchors.centerIn: parent
                anchors.verticalCenterOffset: 1
                glyph: networkButton.kind
                signalPercent: networkButton.strength
                ink: panel.glyphShadow
            }
            NetworkSymbol {
                anchors.centerIn: parent
                glyph: networkButton.kind
                signalPercent: networkButton.strength
                ink: panel.foreground
            }
        }
        MenuHeader {
            id: searchButton
            compactIcon: "search"
            // Offer Search after all desktop commands fit, keeping the
            // full-size status target and the title's existing padding.
            visible: panel.inlineMenus || (panel.compactDesktop && !panel.compactHeaders
                && viewButton.visible && desktopTitle.visible
                && panel.compactMenuSpace - panel.rootWidth(viewButton.text)
                    - desktopTitle.leftPadding - desktopTitle.rightPadding >= Layout.preferredWidth)
            onVisibleChanged: if (!visible) {
                searchPress.cancel()
                if (panel.searchPopup?.visible) panel.searchPopup.close()
                if (panel.selectedMenu === 5) Qt.callLater(panel.restoreAvailableHeader)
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
            Connections {
                target: searchLoader.item
                function onClosed() { searchButton.dismissParkedHint() }
            }
        }
        MenuHeader {
            id: notificationButton
            compactIcon: "notifications"
            text: showIcon ? "" : panel.compactHeaders ? qsTr("Alerts") : qsTr("Notifications")
            hoverEnabled: true
            Accessible.name: qsTr("Notifications")
            Accessible.description: notifications.doNotDisturb ? qsTr("Do Not Disturb is on")
                : notifications.hasNotices ? qsTr("Notifications available") : qsTr("No notifications")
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
                        clockSource: notificationButton.fromClock ? clock : null
                        bridge: panel.bridge
                        controller: notifications
                        bottomLimit: panel.popupBottom(parentPosition.x, width)
                        // Both entry points open the same right-aligned sheet.
                        parentPosition: panel.statusPopupPosition(widthLimit)
                        onClosed: {
                            notificationButton.fromClock = false
                            notificationButton.dismissParkedHint()
                            timeLabel.dismissParkedHint()
                        }
                        onDiagnosticsChanged: Qt.callLater(panel.record)
                    }
                }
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
            function openControls(trigger, shortcut = "") {
                const press = trigger.take()
                const release = panel.bridge.capturePopupInput()
                const popup = ensurePopup()
                if (popup) popup.openPair(press, release, shortcut)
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
                color: controlButton.down || controlButton.visualFocus || (panel.controlCenter?.visible && !networkButton.ownsPopup
                    && !(batteryButton.visible && panel.controlCenter.powerOpen))
                    ? panel.selectedTint : controlButton.hovered ? panel.hoverTint : theme.tokens.colors.transparent
            }
            Loader {
                id: controlLoader
                active: false
                sourceComponent: Component {
                    ControlCenter {
                        parent: controlButton
                        bridge: panel.bridge
                        notificationController: notifications
                        readonly property var services: bridge.controlServices
                        audio: services.audio
                        bluetooth: services.bluetooth
                        network: services.network
                        power: panel.bridge.panelPower
                        profiles: services.profiles
                        bottomLimit: panel.popupBottom(parentPosition.x, fittedWidth)
                        parentPosition: panel.statusPopupPosition(fittedWidth)
                        onOpened: Qt.callLater(panel.record)
                        onClosed: {
                            controlButton.dismissParkedHint()
                            if (batteryButton.visible) batteryButton.dismissParkedHint()
                            if (networkButton.visible) networkButton.dismissParkedHint()
                            Qt.callLater(panel.record)
                        }
                        onClipboardDiagnosticsChanged: Qt.callLater(panel.record)
                    }
                }
            }
        }
        MenuHeader {
            id: timeLabel
            readonly property real textSpan: clock.showDate ? Math.ceil(clock.widestTime) + clockDate.contentWidth
                                                            : clockFace.contentWidth
            Layout.leftMargin: 0
            Layout.rightMargin: 0
            Layout.preferredWidth: clock.reservedWidth + leftPadding + rightPadding
            Layout.fillHeight: true
            Layout.maximumHeight: panel.height
            padding: 0
            leftPadding: panel.compactHeaders ? 2 : 8
            rightPadding: parent.anchors.leftMargin
            focusPolicy: Qt.TabFocus
            onActiveFocusChanged: {
                if (activeFocus) panel.selectedMenu = panel.clockIndex
                else clockPress.cancel()
                panel.record()
            }
            Keys.onLeftPressed: panel.selectMenu(-1)
            Keys.onRightPressed: panel.selectMenu(1)
            Keys.onTabPressed: panel.selectMenu(1)
            Keys.onBacktabPressed: panel.selectMenu(-1)
            onOpenFromKeyboard: {
                notificationButton.fromClock = true
                notificationButton.ensurePopup()?.openKey()
            }
            hoverEnabled: true
            text: panel.clockText
            Accessible.name: qsTr("%1, %2").arg(clock.fullDate).arg(clock.instant.toLocaleTimeString(clock.region, Locale.ShortFormat))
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
            contentItem: PanelLabel {
                id: clockFace
                horizontalAlignment: Text.AlignRight
                text: clock.timeText
                font.weight: Font.Medium
                font.features: { "tnum": 1 }
                Accessible.ignored: true
                // Anchor the date independently when the localized hour gains a digit.
                PanelLabel {
                    id: clockDate
                    anchors.fill: parent
                    anchors.rightMargin: Math.ceil(clock.widestTime)
                    horizontalAlignment: Text.AlignRight
                    font: clockFace.font
                    text: clock.datePrefix
                    visible: clock.showDate
                    Accessible.ignored: true
                }
            }
            background: HeaderHighlight {
                readonly property real emptySpace: Math.max(0, timeLabel.width - timeLabel.rightPadding - timeLabel.textSpan)
                readonly property real sideGap: Math.min(6, emptySpace, timeLabel.rightPadding)
                leadingInset: Math.round(emptySpace - sideGap)
                trailingInset: Math.round(timeLabel.rightPadding - sideGap)
                color: timeLabel.down || timeLabel.visualFocus || (notificationButton.fromClock && panel.notificationCenterOpen)
                    ? panel.selectedTint : timeLabel.hovered ? panel.hoverTint : "transparent"
            }
        }
    }
}
