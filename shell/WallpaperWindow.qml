import QtQuick
import QtQuick.Controls
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: backgroundWindow
    required property var bridge
    required property var background
    readonly property bool primary: background && background.output.primary
    title: background ? "Luma Desktop Background: " + background.name : "Luma Desktop Background"
    transientParent: null
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    // Seed an unmapped window from the latest output. Once visible, the
    // compositor supplies its size via xdg_toplevel.configure in the same
    // Wayland stream as the preferred scale. A separate control snapshot
    // must not race that configure and present the same geometry twice.
    property bool geometryReady: false
    function seedGeometry() {
        if (visible || !background) return
        width = Math.max(1, background.output.width)
        height = Math.max(1, background.output.height)
    }
    onVisibleChanged: if (!visible) seedGeometry()
    Connections {
        target: backgroundWindow.background
        function onOutputChanged() { backgroundWindow.seedGeometry() }
    }
    property bool imageAvailable: false
    visible: geometryReady && bridge.ready && background &&
             (imageAvailable || (primary && (desktopCalendar.shown || desktopWidgets.rows.length > 0)))
    color: image.backdrop
    Component.onCompleted: {
        seedGeometry()
        geometryReady = true
        bridge.bindPanelRoot(backgroundWindow, false)
        // Changing the output list can replace the primary window while
        // its menu is open, without a closed signal from the old popup.
        record()
    }

    // All panel roots receive a refresh on a native focus change.
    function record() {
        if (!primary) return
        const row = openDesktopButton
        bridge.recordWallpaperUi({
            menu: desktopMenu.opened, pending: desktopMenu.awaitingCommand,
            width: desktopMenu.width, height: desktopMenu.height,
            error: desktopMenu.actionError.length > 0,
            open_desktop: desktopMenu.opened ? {
                x: desktopMenu.leftPadding + row.x, y: desktopMenu.topPadding + row.y,
                width: row.width, height: row.height, enabled: row.enabled, focused: row.activeFocus
            } : {}
        })
    }

    // The compositor only targets this surface for a secondary-button
    // gesture. Keep it unfocusable and leave the live widgets alone.
    Connections {
        target: backgroundWindow.bridge
        function onPanelPointerEntered(root) {
            // A retiring remote seat can leave without a button-up.
            // Drop the old capture and its passive grab before the new press.
            if (root !== backgroundWindow || !menuTap.gesture?.pressed) return
            menuTap.gesture.cancelPress()
            menuTap.active = false
            menuTap.active = true
        }
    }
    Loader {
        id: menuTap
        // Keep the handler on its loader. Reparenting it to contentItem
        // can destroy it before the loader when an output is unplugged.
        anchors.fill: parent
        readonly property MenuTap gesture: item as MenuTap
        sourceComponent: MenuTap { parent: menuTap }
    }
    component MenuTap: TapHandler {
        acceptedButtons: Qt.RightButton
        property string press: ""
        function blank(position) {
            const content = backgroundWindow.contentItem
            if (!content.contains(position)) return false
            if (calendarWidget.visible && calendarWidget.contains(calendarWidget.mapFromItem(content, position)))
                return false
            const local = widgetCards.mapFromItem(content, position)
            return !widgetCards.visible || !widgetCards.childAt(local.x, local.y)
        }
        function cancelPress() {
            if (press.length) backgroundWindow.bridge.releasePopupCapture(press)
            press = ""
        }
        onPressedChanged: {
            if (pressed) {
                cancelPress()
                if (!desktopMenu.visible && blank(point.position))
                    press = backgroundWindow.bridge.capturePopupInput()
            } else if (press.length) {
                const capture = press
                Qt.callLater(() => backgroundWindow.bridge.releasePopupCapture(capture))
            }
        }
        onTapped: point => {
            if (!press.length || !blank(point.position)) {
                cancelPress()
                return
            }
            const capture = press
            press = ""
            if (!backgroundWindow.bridge.beginPopupInput(desktopMenu, 4, capture,
                                                        backgroundWindow.bridge.capturePopupInput())) return
            desktopMenu.origin = point.position
            desktopMenu.open()
        }
        onCanceled: cancelPress()
        Component.onDestruction: cancelPress()
    }

    DockMenuControls {
        id: desktopControls
        bridge: backgroundWindow.bridge
        appearance: theme
        verticalDock: false
        onSnapshotRequested: if (desktopMenu.opened) Qt.callLater(backgroundWindow.record)
    }
    Popup {
        id: desktopMenu
        parent: backgroundWindow.contentItem
        popupType: Popup.Window
        readonly property var bridge: backgroundWindow.bridge
        readonly property bool desktopFolderMenu: true
        readonly property Item desktopFolderActionItem: openDesktopButton
        readonly property bool explicitPosition: true
        property point origin: Qt.point(0, 0)
        readonly property point parentPosition: {
            const dock = backgroundWindow.primary && bridge.dockGeometry
            const edge = dock && dock.visible ? bridge.dockPosition : ""
            const left = edge === "left" ? dock.x + dock.width + 6 : 0
            const right = edge === "right" ? dock.x - 6 : backgroundWindow.width
            const bottom = edge === "bottom" ? dock.y - 6 : backgroundWindow.height
            const x = origin.x + width <= right ? origin.x : origin.x - width
            const y = origin.y + height <= bottom ? origin.y : origin.y - height
            return Qt.point(Math.max(0, Math.min(backgroundWindow.width - width,
                                               Math.max(left, Math.min(x, right - width)))),
                            Math.max(0, Math.min(y, bottom - height)))
        }
        onParentPositionChanged: if (opened) bridge.repositionPopup(desktopMenu)
        readonly property var nativeMenuWindow: contentItem.Window.window
        readonly property bool awaitingCommand: pendingLaunch.length > 0
        property string pendingLaunch: ""
        property string pendingLaunchError: ""
        property string actionError: ""
        x: parentPosition.x
        y: parentPosition.y
        width: Math.min(backgroundWindow.width, Math.max(theme.highContrast ? 230 : 214,
                                                         openDesktopButton.implicitWidth + 2 * padding))
        padding: 6
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        Component.onCompleted: bridge.registerPopup(desktopMenu)
        onOpened: {
            if (openDesktopButton.enabled) openDesktopButton.forceActiveFocus(Qt.PopupFocusReason)
            Qt.callLater(backgroundWindow.record)
        }
        onClosed: backgroundWindow.record()
        onWidthChanged: if (visible) Qt.callLater(backgroundWindow.record)
        onHeightChanged: if (visible) Qt.callLater(backgroundWindow.record)
        onAwaitingCommandChanged: if (opened) Qt.callLater(backgroundWindow.record)
        onActionErrorChanged: if (opened) Qt.callLater(backgroundWindow.record)
        onAboutToHide: {
            openDesktopButton.invalidateActivation()
            pendingLaunch = ""
            pendingLaunchError = ""
            actionError = ""
        }
        Connections {
            target: desktopMenu.bridge
            function onLaunchActionFinished(actionId, accepted, reason) {
                if (desktopMenu.pendingLaunch !== actionId) return
                desktopMenu.pendingLaunch = ""
                desktopMenu.actionError = accepted ? "" : desktopMenu.pendingLaunchError
                desktopMenu.pendingLaunchError = ""
            }
        }
        function handleKey(event) {
            if (event.key === Qt.Key_Escape) {
                event.accepted = true
                close()
                return true
            }
            if (![Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End, Qt.Key_Tab, Qt.Key_Backtab].includes(event.key))
                return false
            event.accepted = true
            openDesktopButton.forceActiveFocus(Qt.TabFocusReason)
            return true
        }
        background: PopupBackdrop { appearance: theme; desktopMenu: true }
        contentItem: Column {
            DockMenuControls.LaunchItem {
                id: openDesktopButton
                width: desktopMenu.availableWidth
                controls: desktopControls
                menu: desktopMenu
                height: theme.highContrast ? 36 : 32
                leftPadding: 10
                rightPadding: 10
                verticalPadding: 0
                focusPolicy: Qt.StrongFocus
                font.pixelSize: theme.tokens.font.body
                text: qsTranslate("Shell", "Open Desktop Folder")
                symbol: "OpenDesktop"
                launchTarget: "org.luma.Files.desktop"
                launchDesktopAction: "OpenDesktop"
                launchOwnerKey: "desktop-folder:OpenDesktop"
                launchError: qsTranslate("Shell", "Could not open the Desktop folder. Try again.")
                launchFingerprint: desktopMenu.visible && desktopMenu.bridge.directory.ready
                    ? desktopMenu.bridge.directory.desktopFolderFingerprint || "" : ""
                enabled: launchFingerprint.length > 0
                onEnabledChanged: if (desktopMenu.opened) {
                    if (enabled) forceActiveFocus(Qt.PopupFocusReason)
                    Qt.callLater(backgroundWindow.record)
                }
            }
            Label {
                id: feedback
                width: desktopMenu.availableWidth
                visible: text.length > 0
                text: desktopMenu.visible && !openDesktopButton.enabled
                    ? qsTranslate("Shell", "Desktop folder unavailable. Reopen this menu after restoring it.")
                    : desktopMenu.actionError
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                leftPadding: 10
                rightPadding: 10
                topPadding: 4
                bottomPadding: 4
                color: theme.tokens.colors.text
                Accessible.role: Accessible.StaticText
                Accessible.name: text
                onTextChanged: {
                    if (feedback.text && desktopMenu.opened && desktopMenu.bridge.hasAnnouncementListener())
                        Accessible.announce(feedback.text, Accessible.Polite)
                }
            }
        }
    }

    Luma.WallpaperImage {
        id: image
        anchors.fill: parent
        customSource: backgroundWindow.background ? backgroundWindow.background.source : ""
        loadImage: !!backgroundWindow.background
        // Decode the bundled first-login JPEG before exposing the shell.
        // User-selected images can be much larger and load off the UI thread.
        asynchronous: !usingDefault
        retainWhileLoading: true
        placement: backgroundWindow.background ? backgroundWindow.background.imageFit : "fill"
        onStatusChanged: {
            if (status === Image.Ready) backgroundWindow.imageAvailable = true
            else if (status === Image.Null || status === Image.Error) backgroundWindow.imageAvailable = false
        }
    }

    // Draw behind widgets on each output without adding an input surface.
    Rectangle {
        anchors.fill: parent
        color: "transparent"
        border.width: 5
        border.color: "#94030a17"
        opacity: backgroundWindow.bridge.workspaces.desktop_shown ? 1 : 0
        Behavior on opacity {
            enabled: !theme.reduceMotion && !backgroundWindow.bridge.headlessPreview
            NumberAnimation { duration: theme.tokens.motion.control; easing.type: Easing.OutCubic }
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: 5
            radius: 12
            color: "transparent"
            border.color: theme.highContrast ? "white" : "#66ffffff"
        }
    }

    DesktopCalendar {
        id: calendarWidget
        x: 16
        y: 42
        visible: backgroundWindow.visible && backgroundWindow.primary && desktopCalendar.shown
        onVisibleChanged: Qt.callLater(backgroundWindow.recordCalendar)
        onHeightChanged: Qt.callLater(backgroundWindow.recordCalendar)
    }

    DesktopWidgets {
        id: widgetCards
        x: 16
        y: calendarWidget.visible ? calendarWidget.y + calendarWidget.height + 8 : 42
        visible: backgroundWindow.primary && desktopWidgets.rows.length > 0
    }

    function recordCalendar() {
        if (primary) bridge.recordDesktopCalendarUi(calendarWidget.diagnostics())
    }
    Connections {
        target: desktopCalendar
        function onChanged() { Qt.callLater(backgroundWindow.recordCalendar) }
    }
    Connections {
        target: theme
        function onChanged() {
            if (calendarWidget.visible) Qt.callLater(backgroundWindow.recordCalendar)
        }
    }
}
