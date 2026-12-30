import QtQuick
import QtQuick.Window
import QtQuick.Shapes
import QtQuick.Controls

Rectangle {
    id: chrome
    required property var targetWindow
    required property var appearance
    property string caption: targetWindow.title
    property string displayCaption: caption
    // Menu focus belongs to the Shell. Only the decoration follows the
    // exported menu, never keyboard shortcuts, resize or layout actions.
    property QtObject presentedMenu: null
    property bool menuBarOwner: false
    readonly property bool decoratedActive: targetWindow.active || menuBarOwner || presentedMenu !== null
    Connections {
        target: chrome.targetWindow
        function onActiveChanged() {
            if (chrome.targetWindow.active) chrome.presentedMenu = null
        }
    }
    readonly property color inactiveSidebarSelection: appearance.scheme === "dark" ? "#32ffffff" : "#22000000"
    // Composite over the translucent inactive selection so the midpoint
    // stays legible on both light and dark sidebar materials.
    function sidebarHighlight(active: color): color {
        return appearance.highContrast ? active : Qt.tint(inactiveSidebarSelection, Qt.alpha(active, emphasis))
    }
    MotionValue {
        id: focusTransition
        targetValue: chrome.decoratedActive ? 1 : 0
        duration: chrome.appearance.tokens.motion.control
        animated: chrome.visible && !chrome.appearance.highContrast && !chrome.appearance.reduceMotion
    }
    readonly property real emphasis: focusTransition.value
    function focusColor(resting: color, active: color): color {
        return Qt.rgba(resting.r + (active.r - resting.r) * emphasis,
                       resting.g + (active.g - resting.g) * emphasis,
                       resting.b + (active.b - resting.b) * emphasis,
                       resting.a + (active.a - resting.a) * emphasis)
    }
    readonly property color captionInk: appearance.highContrast ? appearance.tokens.colors.text
        : focusColor(appearance.tokens.colors.muted, appearance.tokens.colors.text)
    // An offscreen header misses the event that brings it under the pointer.
    // Its stationary reveal area can supply that first position in header space.
    property HoverHandler revealPointer: null
    readonly property bool menuVisible: layoutPopup.visible || (windowMenu?.visible ?? false)
    readonly property bool controlsHovered: revealPointer
        ? revealPointer.hovered && controls.contains(Qt.point(
            revealPointer.point.position.x - controls.x, revealPointer.point.position.y - controls.y))
        : controlsHover.hovered
    property bool sectionHeading: false
    property int sectionLeadingWidth: 0
    // A custom header can reserve both ends for interactive controls.
    property int minimumControlCenter: 22
    property real dragStart: controls.x + controls.width + 8
    property real dragEnd: width - resizeHandles.corner
    property bool modalBlocked: false
    property bool documentModified: false
    property bool canClose: true
    property bool canMinimize: true
    property bool canFullscreen: true
    // luma_window_placement_v1.control. Hints only narrow this surface's
    // operations. Do not feed a compositor reply back as an application hint.
    enum Control { Minimize = 1, Maximize = 2, Fullscreen = 4, Unmaximize = 8, Unfullscreen = 16 }
    readonly property int offeredControls: modalBlocked ? 0
        : (canMinimize ? WindowTitleBar.Minimize : 0)
          | (canFullscreen ? WindowTitleBar.Maximize | WindowTitleBar.Fullscreen : 0)
    property int allowedControls: -1
    readonly property bool fillEnabled: !modalBlocked && canFullscreen && targetWindow.visibility !== Window.FullScreen
        && (allowedControls & (targetWindow.visibility === Window.Maximized
                               ? WindowTitleBar.Unmaximize : WindowTitleBar.Maximize)) !== 0
    readonly property bool fullscreenEnabled: !modalBlocked && canFullscreen
        && (allowedControls & (targetWindow.visibility === Window.FullScreen
                               ? WindowTitleBar.Unfullscreen : WindowTitleBar.Fullscreen)) !== 0
    onOfferedControlsChanged: if (appearance && targetWindow)
        appearance.offerWindowControls(targetWindow, offeredControls)
    // Only used with pre-v6 compositors.
    property bool filledBeforeFullscreen: false
    property Menu windowMenu: null
    readonly property alias closeButton: closeControl
    readonly property alias minimizeButton: minimizeControl
    readonly property alias fullscreenButton: fullscreenControl
    readonly property alias resizeFrame: resizeHandles
    readonly property bool compactCaption: width < 320
    // Reserve a second, draggable caption line when the tools crowd out the title.
    property bool stackedCaption: false
    readonly property int captionBand: stackedCaption ? 20 : 0
    // Keep horizontal control placement independent of caption wrapping.
    property int controlBandHeight: 44
    implicitHeight: controlBandHeight + captionBand
    readonly property color tint: appearance.tokens.colors.header
    // Standard window bodies share the backdrop fill. Split toolbars opt out where needed.
    property bool blendIntoContent: true
    property color contentFill: appearance.tokens.colors.window
    property real contentTintAtTop: 0
    readonly property bool blended: blendIntoContent && !appearance.highContrast
    property bool materialActive: false
    property size sidebarSize: Qt.size(0, 0)
    onSidebarSizeChanged: Qt.callLater(updateMaterial)
    readonly property bool materialRequested: appearance.applicationBlur && !appearance.highContrast
        && !modalBlocked && targetWindow.visible && targetWindow.visibility === Window.Windowed
    readonly property real materialBottom: y + height
    readonly property color headerFill: Qt.rgba(tint.r, tint.g, tint.b,
        materialActive ? appearance.tokens.material.titleBarTintAlpha : 1)
    readonly property color sidebarTint: materialActive
        ? focusColor(appearance.tokens.colors.sidebar, appearance.tokens.colors.surface) : appearance.tokens.colors.sidebar
    readonly property bool lightSidebarGlass: materialActive
        && appearance.scheme === "light" && !appearance.highContrast
    readonly property color sidebarFill: Qt.rgba(sidebarTint.r, sidebarTint.g, sidebarTint.b,
        !materialActive ? 1 : appearance.tokens.material.sidebarTintAlpha
            + (lightSidebarGlass
                ? (appearance.tokens.material.activeLightSidebarTintAlpha - appearance.tokens.material.sidebarTintAlpha) * emphasis : 0))
    // Layout follows the visible sidebar even when blur is unavailable.
    // Changing opacity must not move the visual boundary above the controls.
    readonly property bool splitMaterial: sidebarSize.width > 0
    readonly property int sidebarFrameWidth: radius > 0 ? 4 : 0
    readonly property int sidebarInset: splitMaterial ? sidebarFrameWidth : 0
    color: splitMaterial ? "transparent" : headerFill
    // Paint each region once so the sidebar continues behind the controls.
    Rectangle {
        visible: chrome.splitMaterial
        width: chrome.sidebarSize.width
        height: parent.height
        topLeftRadius: chrome.radius
        color: chrome.sidebarFill
    }
    Rectangle {
        visible: chrome.splitMaterial
        x: chrome.sidebarSize.width
        width: Math.max(0, parent.width - x)
        height: parent.height
        topRightRadius: chrome.radius
        color: chrome.headerFill
    }
    // Leave the top edge translucent and meet the content with its exact fill.
    Rectangle {
        id: contentFade
        visible: chrome.blended
        x: chrome.sidebarSize.width
        width: Math.max(0, parent.width - x)
        height: parent.height
        topLeftRadius: chrome.splitMaterial ? 0 : chrome.radius
        topRightRadius: chrome.radius
        readonly property color fillColor: chrome.contentFill
        gradient: Gradient {
            GradientStop {
                position: chrome.contentTintAtTop > 0 ? 0 : 0.2
                color: Qt.rgba(contentFade.fillColor.r, contentFade.fillColor.g,
                               contentFade.fillColor.b, chrome.contentTintAtTop)
            }
            GradientStop { position: 1; color: contentFade.fillColor }
        }
    }
    radius: targetWindow.visibility === Window.Windowed ? appearance.tokens.radius.window : 0
    bottomLeftRadius: 0
    bottomRightRadius: 0

    // Continue the inset frame into the translucent toolbar without a hard seam.
    Rectangle {
        visible: chrome.materialActive && chrome.blended && chrome.sidebarInset > 0
        x: chrome.sidebarSize.width
        width: Math.min(14, Math.max(0, parent.width - x - chrome.radius))
        height: parent.height
        gradient: Gradient {
            orientation: Gradient.Horizontal
            GradientStop { position: 0; color: chrome.appearance.tokens.colors.window }
            GradientStop { position: 1; color: Qt.alpha(chrome.appearance.tokens.colors.window, 0) }
        }
    }

    // Frame the continuous surface across the title and the places column.
    // The frame has no input handlers and leaves the list geometry intact.
    Loader {
        active: chrome.sidebarInset > 0
        width: chrome.sidebarSize.width
        height: chrome.targetWindow.height
        sourceComponent: Rectangle {
            color: "transparent"
            radius: chrome.radius
            border.width: chrome.sidebarInset
            border.color: chrome.appearance.tokens.colors.window
            topRightRadius: 0
            bottomRightRadius: 0
            Accessible.ignored: true
            // Follow the whole inset, including the title, with a single glass edge.
            Rectangle {
                anchors.fill: parent
                anchors.margins: parent.border.width
                radius: parent.radius - parent.border.width
                visible: chrome.materialActive && !chrome.appearance.highContrast
                color: "transparent"
                border.width: 1
                border.color: chrome.appearance.scheme === "dark"
                    ? chrome.focusColor("#16ffffff", "#32ffffff")
                    : chrome.focusColor("#48ffffff", "#92ffffff")
                // Fade the rim inward without tinting the sidebar content.
                Repeater {
                    model: parent.visible ? 3 : 0
                    Rectangle {
                        required property int index
                        anchors.fill: parent
                        anchors.margins: index + 1
                        radius: parent.radius - anchors.margins
                        color: "transparent"
                        border.color: parent.border.color
                        opacity: [0.45, 0.22, 0.09][index]
                    }
                }
                // Catch light on the upper lip and shade the lower lip.
                // Taper both strokes before the curved corners.
                Repeater {
                    model: parent.visible ? 2 : 0
                    Rectangle {
                        id: lip
                        required property int index
                        x: parent.radius
                        width: parent.width - 2 * x
                        height: 1
                        y: index ? parent.height - height : 0
                        readonly property color ink: index ? "#44091830" : "#66ffffff"
                        gradient: Gradient {
                            orientation: Gradient.Horizontal
                            GradientStop { position: 0; color: Qt.alpha(lip.ink, 0) }
                            GradientStop { position: 0.18; color: lip.ink }
                            GradientStop { position: 0.82; color: lip.ink }
                            GradientStop { position: 1; color: Qt.alpha(lip.ink, 0) }
                        }
                    }
                }
            }
            // Round only the inner edge where the frame joins the list.
            Repeater {
                model: 2
                Shape {
                    id: corner
                    required property int index
                    width: Math.max(0, parent.radius - parent.border.width)
                    height: width
                    x: parent.width - parent.radius
                    y: index ? parent.height - parent.radius : parent.border.width
                    rotation: index ? 90 : 0
                    ShapePath {
                        strokeColor: "transparent"
                        fillColor: chrome.appearance.tokens.colors.window
                        PathLine { x: corner.width; y: 0 }
                        PathLine { x: corner.width; y: corner.height }
                        PathArc {
                            x: 0; y: 0
                            radiusX: corner.width; radiusY: corner.height
                            direction: PathArc.Counterclockwise
                        }
                    }
                }
            }
        }
    }

    function updateMaterial() {
        const content = targetWindow.contentItem
        const origin = mapToItem(content, 0, 0)
        materialActive = appearance.updateWindowMaterial(targetWindow,
            Math.round(origin.x + content.x), Math.round(origin.y + content.y),
            Math.round(width), Math.round(height), Math.round(radius),
            Math.round(sidebarSize.width), Math.round(targetWindow.height - sidebarSize.height),
            Math.round(sidebarSize.height),
            materialRequested && width > 0 && height > 0)
    }
    property bool altHeld: false
    onAltHeldChanged: {
        // layoutAllowed may still reflect the old modifier here. The timer
        // checks it after the bindings and focus have settled.
        if (!altHeld && greenHovered && !fullscreenControl.down)
            layoutDelay.restart()
    }
    readonly property bool zoomModifier: altHeld && targetWindow.visibility !== Window.FullScreen
    Component.onCompleted: {
        appearance.observeTitleKeys(targetWindow)
        appearance.offerWindowControls(targetWindow, offeredControls)
        Qt.callLater(updateMaterial)
    }
    onWidthChanged: Qt.callLater(updateMaterial)
    onHeightChanged: Qt.callLater(updateMaterial)
    onXChanged: Qt.callLater(updateMaterial)
    onYChanged: Qt.callLater(updateMaterial)
    onRadiusChanged: Qt.callLater(updateMaterial)
    onMaterialRequestedChanged: Qt.callLater(updateMaterial)
    Connections {
        target: chrome.appearance
        function onMenuDecorationChanged(window, presented) {
            if (window === chrome.targetWindow) chrome.menuBarOwner = presented
        }
        function onWindowControlsChanged(window, available) {
            if (window === chrome.targetWindow) chrome.allowedControls = available
        }
        function onTitleAltChanged(window, held) {
            if (window === chrome.targetWindow) chrome.altHeld = held
        }
        function onWindowMaterialChanged() { Qt.callLater(chrome.updateMaterial) }
    }
    WindowResizeFrame {
        id: resizeHandles
        emphasis: chrome.emphasis
        parent: chrome.parent
        targetWindow: chrome.targetWindow
        appearance: chrome.appearance
        modalBlocked: chrome.modalBlocked
    }

    function zoom() {
        layoutPopup.close()
        if (!fillEnabled) return
        if (targetWindow.visibility === Window.Maximized) targetWindow.showNormal()
        else targetWindow.showMaximized()
    }
    function doubleClickTitleBar() {
        if (modalBlocked || targetWindow.visibility === Window.FullScreen) return
        switch (appearance.titleBarDoubleClick) {
        case "none": return
        case "minimize":
            if (minimizeControl.enabled) targetWindow.showMinimized()
            return
        default: zoom()
        }
    }
    function fullscreen() {
        layoutPopup.close()
        if (!fullscreenEnabled) return
        if (appearance.requestWindowFullscreen(targetWindow, targetWindow.visibility !== Window.FullScreen)) return
        if (targetWindow.visibility === Window.FullScreen) {
            if (filledBeforeFullscreen) targetWindow.showMaximized()
            else targetWindow.showNormal()
        } else {
            filledBeforeFullscreen = targetWindow.visibility === Window.Maximized
            targetWindow.showFullScreen()
        }
    }
    function box(item) {
        const point = item.mapToItem(targetWindow.contentItem, 0, 0)
        return {x: point.x + targetWindow.contentItem.x, y: point.y + targetWindow.contentItem.y,
            width: item.width, height: item.height, enabled: item.enabled, focused: item.activeFocus,
            hovered: item.hovered, down: item.down, visualFocus: item.visualFocus, name: item.text, fill: String(item.fill),
            symbol: {shape: item.symbol, target: item.symbolMotion.targetValue, progress: item.symbolMotion.value,
                start: item.symbolMotion.startValue, running: item.symbolMotion.running}}
    }
    function diagnostics() {
        const point = dragZone.mapToItem(targetWindow.contentItem, 0, 0)
        const menuOpened = windowMenu !== null && windowMenu.opened
        const selected = menuOpened && windowMenu.currentIndex >= 0
            ? windowMenu.itemAt(windowMenu.currentIndex) : null
        const selectedOrigin = selected ? selected.mapToItem(targetWindow.contentItem, 0, 0) : null
        return {active: targetWindow.active, blocked: modalBlocked, caption: caption, visibility: targetWindow.visibility,
            offeredControls: offeredControls, allowedControls: allowedControls,
            materialActive: materialActive, menuBarOwner: menuBarOwner, decoratedActive: decoratedActive,
            layoutShortcut: layoutPopup.opened && moveHeading.visible ? directionKey.symbol : "",
            layoutHeading: layoutPopup.opened && moveHeading.visible ? moveHeading.text : "",
            tileActions: layoutPopup.opened && tileGrid.visible ? Array.from({length: tileButtons.count}, (_, index) => {
                const button = tileButtons.itemAt(index)
                const point = button.mapToItem(targetWindow.contentItem, 0, 0)
                return {x: point.x + targetWindow.contentItem.x, y: point.y + targetWindow.contentItem.y,
                        width: button.width, height: button.height, enabled: button.enabled, visible: button.visible}
            }) : [],
            layoutActions: layoutPopup.opened ? [fillRow, centerRow, fullRow].filter(row => row.visible).map(row => {
                const point = row.mapToItem(targetWindow.contentItem, 0, 0)
                return {x: point.x + targetWindow.contentItem.x, y: point.y + targetWindow.contentItem.y,
                        width: row.width, height: row.height, name: row.text}
            }) : [],
            menuOpened: menuOpened,
            menuSelection: selected ? selected.text : "",
            menuSelectionFocused: selected ? selected.activeFocus : false,
            menuSelectionRect: selected ? {x: selectedOrigin.x + targetWindow.contentItem.x,
                y: selectedOrigin.y + targetWindow.contentItem.y, width: selected.width, height: selected.height} : null,
            height: height, captionWidth: captionLabel.width, displayCaption: displayCaption,
            close: box(closeControl), minimize: box(minimizeControl), fullscreen: box(fullscreenControl),
            drag: {x:point.x + targetWindow.contentItem.x,y:point.y + targetWindow.contentItem.y,width:dragZone.width,height:dragZone.height}}
    }
    function popupHasFocus() {
        const overlay = Overlay.overlay
        for (let item = targetWindow.activeFocusItem; item; item = item.parent) {
            if (item === overlay) return true
        }
        return false
    }
    function availableLayouts() {
        if (!canFullscreen || modalBlocked || targetWindow.visibility === Window.FullScreen) return 0
        return appearance.windowLayout(targetWindow, 0)
    }
    function openWindowMenu(anchor, x, y, keyboard) {
        layoutPopup.close()
        if (windowMenu) return
        // A new accessible popup and rows let readers distinguish rapid reopenings.
        windowMenu = windowMenuComponent.createObject(chrome, {
            choices: availableLayouts(),
            keyboardOpening: keyboard,
            waitingForOpeningAltRelease: keyboard,
            pointerNavigation: !keyboard || !windowMenuPointer.hovered,
            openingPointer: windowMenuPointer.point.scenePosition
        })
        windowMenu.popup(anchor, x, y)
    }
    HoverHandler {
        id: windowMenuPointer
        parent: chrome.targetWindow.contentItem
    }
    HoverHandler {
        parent: chrome.windowMenu?.visible ? chrome.windowMenu.contentItem : chrome
        enabled: !!chrome.windowMenu?.visible && !chrome.windowMenu.pointerNavigation
        onPointChanged: {
            const menu = chrome.windowMenu
            if (!hovered || !menu?.visible || menu.pointerNavigation) return
            const position = point.scenePosition
            if (position.x !== menu.openingPointer.x || position.y !== menu.openingPointer.y)
                menu.pointerNavigation = true
        }
    }
    Shortcut {
        sequence: "Alt+Space"
        autoRepeat: false
        enabled: !chrome.modalBlocked && !chrome.windowMenu && !chrome.popupHasFocus()
        onActivated: chrome.openWindowMenu(chrome, 0, chrome.height, true)
    }
    Shortcut { sequence: "F11"; enabled: chrome.fullscreenEnabled; autoRepeat: false; onActivated: chrome.fullscreen() }
    Rectangle {
        visible: !chrome.blended
        anchors.bottom: parent.bottom
        x: chrome.sidebarSize.width
        width: parent.width - x
        height: 1
        color: chrome.appearance.tokens.colors.text
        opacity: chrome.appearance.highContrast ? 1 : 0.10
    }
    Item {
        id: controls
        anchors.left: parent.left
        // The red disc sits 11 px into the group. Match its left and top
        // insets even when a unified toolbar grows from 44 to 52 px.
        anchors.leftMargin: Math.max(chrome.minimumControlCenter, chrome.controlBandHeight / 2) - 11
        anchors.verticalCenter: parent.verticalCenter
        anchors.verticalCenterOffset: -chrome.captionBand / 2
        width: 63; height: 28
        HoverHandler { id: controlsHover }
        ChromeButton {
            id: closeControl
            // 20px visual pitch inside the existing 21px pointer targets.
            opticalOffset: 1
            documentModified: chrome.documentModified
            x: 0; appearance: chrome.appearance; indicatorColor: appearance.tokens.colors.chromeClose
            text: qsTr("Close %1").arg(chrome.caption); symbol: "close"
            activation: focusTransition; groupHovered: chrome.controlsHovered
            enabled: chrome.canClose && !chrome.modalBlocked
            onClicked: chrome.targetWindow.close()
        }
        ChromeButton {
            id: minimizeControl
            x: 21; appearance: chrome.appearance; indicatorColor: appearance.tokens.colors.chromeMinimize
            text: qsTr("Minimize %1").arg(chrome.caption); symbol: "minimize"
            activation: focusTransition; groupHovered: chrome.controlsHovered
            enabled: chrome.canMinimize && !chrome.modalBlocked && (chrome.allowedControls & WindowTitleBar.Minimize) !== 0
                && chrome.targetWindow.visibility !== Window.FullScreen
            onClicked: chrome.targetWindow.showMinimized()
        }
        ChromeButton {
            id: fullscreenControl
            opticalOffset: -1
            x: 42; appearance: chrome.appearance; indicatorColor: appearance.tokens.colors.chromeFullscreen
            hintText: chrome.zoomModifier
                ? (chrome.targetWindow.visibility === Window.Maximized ? qsTr("Restore size") : qsTr("Fill work area"))
                : (chrome.targetWindow.visibility === Window.FullScreen ? qsTr("Exit fullscreen") : qsTr("Enter fullscreen"))
            text: hintText + " — " + chrome.caption
            symbol: chrome.zoomModifier ? "zoom" : chrome.targetWindow.visibility === Window.FullScreen ? "restore" : "expand"
            activation: focusTransition
            // Keep the menu owner identifiable after the pointer enters the layout grid.
            groupHovered: chrome.controlsHovered || layoutPopup.visible
            enabled: chrome.zoomModifier ? chrome.fillEnabled : chrome.fullscreenEnabled
            // A modifier change must not turn a held zoom into fullscreen
            // (or vice versa). Keep the live glyph, cancel the old press.
            property bool actionChangedWhileHeld: false
            onSymbolChanged: if (pressed) actionChangedWhileHeld = true
            onPressed: {
                layoutDelay.stop()
                actionChangedWhileHeld = false
            }
            onCanceled: actionChangedWhileHeld = false
            onClicked: {
                if (actionChangedWhileHeld) {
                    actionChangedWhileHeld = false
                    if (chrome.greenHovered && chrome.layoutAllowed) layoutDelay.restart()
                    return
                }
                if (chrome.zoomModifier) chrome.zoom()
                else chrome.fullscreen()
            }
        }
    }
    // The fixed edge sensor receives the first hover before the fullscreen
    // controls slide into place. Use its coordinates for both ink and intent.
    readonly property bool greenHovered: revealPointer
        ? controlsHovered && fullscreenControl.contains(Qt.point(
            revealPointer.point.position.x - controls.x - fullscreenControl.x,
            revealPointer.point.position.y - controls.y - fullscreenControl.y))
        : fullscreenControl.hovered
    // Keep the travel delay for the gap to the popup, but yield immediately
    // when the pointer settles on another window control.
    readonly property bool neighboringControlHovered: closeControl.hovered || minimizeControl.hovered
    onNeighboringControlHoveredChanged: if (neighboringControlHovered && layoutPopup.visible) layoutPopup.close()
    onGreenHoveredChanged: {
        if (greenHovered && layoutAllowed) layoutDelay.restart()
        else layoutDelay.stop()
    }
    readonly property bool layoutAllowed: !zoomModifier && targetWindow.active && fullscreenControl.enabled
        && !windowMenu && !modalBlocked && !popupHasFocus()
    onLayoutAllowedChanged: {
        if (!layoutAllowed) {
            layoutDelay.stop()
            layoutPopup.close()
        }
    }
    Connections {
        target: chrome.targetWindow
        // Compositor shortcuts can tile a window without changing its
        // visibility. Discard the old choices even if the pointer stays inside.
        function onWidthChanged() { if (layoutPopup.visible) layoutPopup.close() }
        function onHeightChanged() { if (layoutPopup.visible) layoutPopup.close() }
        function onVisibilityChanged() {
            layoutDelay.stop()
            layoutPopup.close()
        }
    }
    Timer {
        id: layoutDelay
        interval: 500
        onTriggered: {
            if (chrome.layoutAllowed && greenHovered && !fullscreenControl.down) {
                layoutPopup.choices = chrome.availableLayouts()
                layoutPopup.open()
            }
        }
    }
    // Keep the open menu reachable during a slow crossing. Only observe
    // hover here so the green button's click target stays unchanged.
    Item {
        visible: layoutPopup.visible
        x: controls.x + fullscreenControl.x
        y: controls.y + controls.height
        width: fullscreenControl.width
        height: layoutPopup.toolbarGap
        HoverHandler { id: layoutGapHover }
    }
    Timer {
        interval: 220
        running: layoutPopup.visible && !greenHovered && !layoutGapHover.hovered && !layoutHover.hovered
        onTriggered: layoutPopup.close()
    }
    Shortcut {
        sequence: "Escape"
        enabled: layoutPopup.visible
        onActivated: layoutPopup.close()
    }
    function actionRadius(inset) {
        return chrome.appearance.highContrast ? 7 : chrome.appearance.tokens.radius.panel - inset
    }
    component LayoutAction: Button {
        id: entry
        required property bool expand
        width: parent.width
        height: tileGrid.compact ? 24 : 32
        hoverEnabled: true
        focusPolicy: Qt.NoFocus
        Accessible.name: text
        padding: 0
        readonly property color ink: hovered || down ? chrome.appearance.tokens.colors.onAccent
            : chrome.appearance.tokens.colors.text
        background: Rectangle {
            radius: chrome.actionRadius(layoutPopup.padding)
            color: entry.hovered || entry.down ? chrome.appearance.tokens.colors.accent : "transparent"
        }
        Accessible.description: contentItem.bindingText
        contentItem: WindowActionContent {
            kind: entry === fullRow ? "fullscreen" : entry === centerRow ? "center" : "fill"
            expand: entry.expand
            ink: entry.ink
            label: entry.text
            selected: entry.hovered || entry.down
        }
    }
    component WindowActionContent: Item {
        required property string kind
        required property color ink
        required property string label
        required property bool expand
        required property bool selected
        id: row
        readonly property string bindingText: kind === "center" ? "Ctrl+Super+C" : kind === "fullscreen" ? "F11"
            : kind === "minimize" && enabled ? "Super+M"
            : kind === "fill" ? (expand ? "Ctrl+Super+F" : "Ctrl+Super+R") : ""
        Accessible.ignored: true
        Rectangle {
            visible: row.kind === "close" || row.kind === "minimize"
            x: 10
            anchors.verticalCenter: parent.verticalCenter
            width: 15
            height: 15
            radius: 8
            color: "transparent"
            border.color: row.ink
            Rectangle {
                anchors.centerIn: parent
                width: 8; height: 1.5; radius: 1
                rotation: row.kind === "close" ? 45 : 0
                color: row.ink
            }
            Rectangle {
                visible: row.kind === "close"
                anchors.centerIn: parent
                width: 8; height: 1.5; radius: 1
                rotation: -45
                color: row.ink
            }
        }
        Rectangle {
            visible: row.kind === "fill" || row.kind === "center"
            x: 9
            anchors.verticalCenter: parent.verticalCenter
            width: 17
            height: 13
            radius: 3
            color: "transparent"
            border.color: row.ink
            Rectangle {
                anchors.centerIn: parent
                width: row.expand ? 11 : 7
                height: row.expand ? 7 : 5
                radius: 1
                color: row.ink
            }
            Repeater {
                model: row.kind === "center" ? 4 : 0
                delegate: Rectangle {
                    required property int index
                    readonly property bool upright: index < 2
                    width: upright ? 1 : 3
                    height: upright ? 3 : 1
                    x: upright ? 8 : index === 2 ? -1 : 15
                    y: upright ? (index === 0 ? -1 : 11) : 6
                    color: row.ink
                }
            }
        }
        Shape {
            visible: row.kind === "fullscreen"
            x: 10
            anchors.verticalCenter: parent.verticalCenter
            width: 15
            height: width
            ShapePath {
                fillColor: row.ink
                strokeColor: row.ink
                strokeWidth: 1.25
                joinStyle: ShapePath.RoundJoin
                PathSvg {
                    path: row.expand ? "M1.5 1.5H9.5L1.5 9.5ZM13.5 13.5H5.5L13.5 5.5Z"
                        : "M6 6V1L1 6ZM9 9V14L14 9Z"
                }
            }
        }
        ShortcutLabel {
            id: accelerator
            alignKey: true
            visible: !!row.bindingText && row.width >= Math.max(178, actionCaption.implicitWidth + implicitWidth + 53)
            anchors.right: parent.right
            anchors.rightMargin: 10
            anchors.verticalCenter: parent.verticalCenter
            shortcut: row.bindingText
            color: row.selected ? row.ink : chrome.appearance.tokens.colors.muted
            font.pixelSize: chrome.appearance.tokens.font.small
            Accessible.ignored: true
        }
        Label {
            id: actionCaption
            anchors.left: parent.left
            anchors.leftMargin: 35
            anchors.right: parent.right
            anchors.rightMargin: accelerator.visible ? accelerator.width + 18 : 6
            anchors.verticalCenter: parent.verticalCenter
            color: row.ink
            text: row.label
            elide: Text.ElideRight
            font.pixelSize: chrome.appearance.tokens.font.body
        }
    }
    Popup {
        id: layoutPopup
        // Fade in without moving the hit targets under an approaching pointer.
        // Dismiss immediately so another hover cannot hit a departing menu.
        enter: Transition {
            NumberAnimation {
                property: "opacity"
                from: 0
                to: 1
                duration: chrome.appearance.reduceMotion || chrome.appearance.highContrast
                    ? 0 : chrome.appearance.tokens.motion.control
                easing.type: Easing.OutCubic
            }
        }
        property int choices: 0
        // Reserve the lower rim when the menu sits inside a short tiled window.
        readonly property real heightBelowButtons: chrome.targetWindow.height - controls.y - controls.height - 4
        // A short Files or Settings window can leave just 56px below the lights.
        // Put the two command rows beside the tiles when stacking them would clip.
        readonly property bool sideBySide: chrome.width >= 320 && (choices & 0x1ef) !== 0
            && heightBelowButtons < 2 * 5 + (tileGrid.hasCorners ? 2 * 26 + 2 : 26) + 2 * 24
        readonly property real fullMenuHeight: 2 * padding + 22 + 2 * 36 + tileGrid.rowSpacing + 7 + 3 * 32
        // Clear the toolbar without sacrificing any commands in short windows.
        readonly property real toolbarGap: Math.min(5, Math.max(0, heightBelowButtons - fullMenuHeight))
        readonly property real roomBelowControls: heightBelowButtons - toolbarGap
        readonly property int actionCount: (fillRow.visible ? 2 : 1) + (centerRow.visible ? 1 : 0)
        readonly property int separatorHeight: tileGrid.compact ? 5 : 7
        function apply(choice) {
            close()
            chrome.appearance.windowLayout(chrome.targetWindow, choice)
        }
        parent: chrome
        x: 12
        y: controls.y + controls.height + toolbarGap
        width: Math.min(sideBySide ? 396 : 200, chrome.width - 24)
        padding: heightBelowButtons < 58 ? 4 : 5
        focus: false
        modal: false
        closePolicy: Popup.CloseOnPressOutside
        background: MenuSurface { appearance: chrome.appearance }
        contentItem: Grid {
            // Hiding the popup alone leaves a grabbed button armed until release.
            enabled: layoutPopup.visible
            columns: layoutPopup.sideBySide ? 2 : 1
            columnSpacing: 8
            Accessible.name: qsTr("Window layout")
            Accessible.role: Accessible.Grouping
            HoverHandler { id: layoutHover; margin: 5 }
            Label {
                id: moveHeading
                visible: tileGrid.visible && !layoutPopup.sideBySide && layoutPopup.roomBelowControls >= 2 * layoutPopup.padding
                    + height + tileGrid.implicitHeight + layoutPopup.separatorHeight
                    + layoutPopup.actionCount * fullRow.height
                width: parent.width
                height: tileGrid.compact ? 20 : 22
                leftPadding: 9
                verticalAlignment: Text.AlignVCenter
                readonly property var hoveredTile: {
                    for (let i = 0; i < tileButtons.count; ++i) {
                        const tile = tileButtons.itemAt(i)
                        if (tile?.visible && tile.enabled && tile.hovered) return tile
                    }
                    return null
                }
                text: hoveredTile?.modelData ?? qsTr("Move & Resize")
                rightPadding: directionKey.visible ? directionKey.implicitWidth + 16 : 0
                ShortcutLabel {
                    id: directionKey
                    alignKey: true
                    anchors.right: parent.right
                    anchors.rightMargin: 10
                    anchors.verticalCenter: parent.verticalCenter
                    visible: !!shortcut
                    shortcut: moveHeading.hoveredTile?.binding ?? ""
                    color: moveHeading.color
                    font.pixelSize: moveHeading.font.pixelSize
                    font.weight: Font.Normal
                    Accessible.ignored: true
                }
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: chrome.appearance.tokens.colors.muted
                font.pixelSize: chrome.appearance.tokens.font.small
                font.weight: Font.DemiBold
            }
            Grid {
                id: tileGrid
                columns: 4
                readonly property bool hasCorners: (layoutPopup.choices & 0x1e0) !== 0
                readonly property bool compact: layoutPopup.roomBelowControls < 2 * layoutPopup.padding
                    + 22 + (hasCorners ? 2 * 36 + rowSpacing : 36) + 7 + layoutPopup.actionCount * 32
                visible: hasCorners || (layoutPopup.choices & 15) !== 0
                width: layoutPopup.sideBySide ? Math.floor((parent.width - parent.columnSpacing) / 2) : parent.width
                rowSpacing: layoutPopup.sideBySide ? 0 : 2
                // Give each pixel of the shared strip to exactly one button.
                function boundary(column) { return Math.round(width * column / columns) }
                Repeater {
                    id: tileButtons
                    model: [qsTr("Tile left"), qsTr("Tile right"), qsTr("Tile top"), qsTr("Tile bottom"),
                            qsTr("Tile top left"), qsTr("Tile top right"),
                            qsTr("Tile bottom left"), qsTr("Tile bottom right")]
                    delegate: Button {
                        id: tile
                        required property int index
                        required property string modelData
                        readonly property int columnIndex: index % tileGrid.columns
                        width: tileGrid.boundary(columnIndex + 1) - tileGrid.boundary(columnIndex)
                        height: layoutPopup.sideBySide ? 24 : tileGrid.compact ? 26 : 36
                        padding: 0
                        // Bit 4 is reserved for restoring the floating rectangle.
                        readonly property int choice: 1 << (index < 4 ? index : index + 1)
                        visible: index < 4 || tileGrid.hasCorners
                        enabled: !!(layoutPopup.choices & choice)
                        hoverEnabled: true
                        focusPolicy: Qt.NoFocus
                        Accessible.name: modelData
                        readonly property string binding: enabled && index < 4
                            ? "Ctrl+Super+" + ["Left", "Right", "Up", "Down"][index] : ""
                        Accessible.description: binding
                        ToolTip.text: binding ? modelData + "   " + binding : modelData
                        ToolTip.visible: hovered && (!moveHeading.visible || moveHeading.truncated)
                        ToolTip.delay: 600
                        onClicked: layoutPopup.apply(choice)
                        readonly property bool selected: enabled && (hovered || down)
                        readonly property color ink: selected ? chrome.appearance.tokens.colors.onAccent
                            : chrome.appearance.tokens.colors.text
                        background: Item {
                            // One recessed strip for halves, another for corners.
                            Rectangle {
                                visible: !chrome.appearance.highContrast
                                anchors.fill: parent
                                topLeftRadius: tile.index % 4 === 0 ? 8 : 0
                                bottomLeftRadius: topLeftRadius
                                topRightRadius: tile.index % 4 === 3 ? 8 : 0
                                bottomRightRadius: topRightRadius
                                color: chrome.appearance.tokens.colors.text
                                opacity: chrome.appearance.scheme === "dark" ? 0.09 : 0.055
                            }
                            Rectangle {
                                visible: tile.selected
                                anchors.fill: parent
                                anchors.margins: chrome.appearance.highContrast || tileGrid.compact ? 0 : 2
                                radius: 8 - anchors.margins
                                color: chrome.appearance.tokens.colors.accent
                            }
                        }
                        contentItem: Item {
                            opacity: tile.enabled ? 1 : 0.32
                            Rectangle {
                                anchors.centerIn: parent
                                width: 30
                                height: 22
                                radius: 4
                                border.color: tile.selected || chrome.appearance.highContrast
                                    ? tile.ink : Qt.alpha(tile.ink, 0.55)
                                color: "transparent"
                                // Keep every pane in the same position as the
                                // target work area, including the unoccupied ones.
                                Repeater {
                                    model: tile.index < 4 ? 2 : 4
                                    Rectangle {
                                        required property int index
                                        readonly property bool selected: index === (tile.index < 4
                                            ? tile.index % 2 : tile.index - 4)
                                        readonly property bool horizontalSplit: tile.index === 2 || tile.index === 3
                                        x: horizontalSplit || index % 2 === 0 ? 3 : 16
                                        y: (horizontalSplit ? index : Math.floor(index / 2)) === 0 ? 3 : 12
                                        width: horizontalSplit ? 24 : 11
                                        height: tile.index < 2 ? 16 : 7
                                        radius: 2
                                        color: selected && tile.enabled && !tile.selected
                                            ? chrome.appearance.tokens.colors.accent : tile.ink
                                        opacity: selected ? 1 : chrome.appearance.highContrast ? 0 : 0.12
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Item {
                visible: moveHeading.visible
                width: parent.width
                height: layoutPopup.separatorHeight
                Rectangle {
                    anchors.centerIn: parent
                    width: parent.width - 16
                    height: 1
                    color: chrome.appearance.tokens.colors.text
                    opacity: chrome.appearance.highContrast ? 1 : 0.16
                }
            }
            Column {
                width: layoutPopup.sideBySide ? parent.width - parent.columnSpacing - tileGrid.width : parent.width
                LayoutAction {
                    id: fillRow
                    visible: chrome.targetWindow.visibility !== Window.FullScreen
                    expand: !(layoutPopup.choices & 16) && chrome.targetWindow.visibility !== Window.Maximized
                    text: expand ? qsTr("Fill work area") : qsTr("Restore size")
                    onClicked: (layoutPopup.choices & 16) ? layoutPopup.apply(16) : chrome.zoom()
                }
                LayoutAction {
                    id: centerRow
                    // Keep the original compact menu when a third row would
                    // displace the tile heading or clip a fullscreen command.
                    visible: (layoutPopup.choices & 512) !== 0 && layoutPopup.roomBelowControls >= layoutPopup.fullMenuHeight
                    expand: false
                    text: qsTr("Center")
                    onClicked: layoutPopup.apply(512)
                }
                LayoutAction {
                    id: fullRow
                    expand: chrome.targetWindow.visibility !== Window.FullScreen
                    text: expand ? qsTr("Enter fullscreen") : qsTr("Exit fullscreen")
                    onClicked: chrome.fullscreen()
                }
            }
        }
    }
    component TitleDragArea: Item {
        id: titleArea
        enabled: !chrome.modalBlocked
        // Request the move while Qt still has the pointer press serial.
        // A modifier delivered through the IME can replace it before the
        // first motion. The compositor decides when to detach a tiled window.
        MouseArea {
            id: titlePress
            anchors.fill: parent
            acceptedButtons: Qt.LeftButton
            enabled: chrome.targetWindow.visibility === Window.Windowed
                  || chrome.targetWindow.visibility === Window.Maximized
            // A system move takes the pointer away from Qt. When it returns
            // after Esc, a quick retry at the original position can look
            // like a double click even though the pointer travelled away.
            hoverEnabled: true
            property point pressPosition
            property bool withinClick: false
            // A completed system move can put the pointer back at the
            // same local point. Keep only Qt's second press until its
            // own motion or release distinguishes a drag from a click.
            property bool pendingDoubleClick: false
            // Qt can pair a drag with the next click. If we ignore that
            // pairing, let this click start a new double click.
            Timer { id: ignoredPair; interval: Qt.styleHints.mouseDoubleClickInterval }
            function resetClick() {
                ignoredPair.stop()
                withinClick = false
                pendingDoubleClick = false
            }
            Connections {
                target: chrome.targetWindow
                function onWidthChanged() { titlePress.resetClick() }
                function onHeightChanged() { titlePress.resetClick() }
                function onVisibilityChanged() { titlePress.resetClick() }
            }
            function moved(px: real, py: real): bool {
                return Math.hypot(px - pressPosition.x, py - pressPosition.y) > Qt.styleHints.startDragDistance
            }
            onPositionChanged: mouse => {
                if (!withinClick || !moved(mouse.x, mouse.y)) return
                withinClick = false
                if (pendingDoubleClick) {
                    pendingDoubleClick = false
                    if (pressed && (mouse.buttons & Qt.LeftButton))
                        chrome.targetWindow.startSystemMove()
                }
            }
            onPressed: mouse => {
                const paired = (mouse.flags & Qt.MouseEventCreatedDoubleClick) !== 0
                pendingDoubleClick = withinClick && (paired || (ignoredPair.running
                    && Math.hypot(mouse.x - pressPosition.x, mouse.y - pressPosition.y) <= Qt.styleHints.mouseDoubleClickDistance))
                if (paired && !withinClick) ignoredPair.restart()
                else ignoredPair.stop()
                withinClick = true
                pressPosition = Qt.point(mouse.x, mouse.y)
                if (!pendingDoubleClick)
                    chrome.targetWindow.startSystemMove()
            }
            onReleased: mouse => {
                if (!pendingDoubleClick) return
                resetClick()
                if (!moved(mouse.x, mouse.y))
                    chrome.doubleClickTitleBar()
            }
            onCanceled: {
                if (pendingDoubleClick) resetClick()
            }
        }
        TapHandler {
            acceptedButtons: Qt.RightButton
            onTapped: point => chrome.openWindowMenu(titleArea, point.position.x, point.position.y, false)
        }
    }
    TitleDragArea {
        id: dragZone
        anchors.left: parent.left; anchors.leftMargin: chrome.dragStart
        anchors.right: parent.right; anchors.top: parent.top; anchors.bottom: parent.bottom
        anchors.topMargin: resizeHandles.edge
        anchors.rightMargin: chrome.width - chrome.dragEnd
        anchors.bottomMargin: chrome.captionBand
    }
    TitleDragArea {
        visible: chrome.stackedCaption
        anchors.bottom: parent.bottom
        x: resizeHandles.edge
        width: parent.width - 2 * x
        height: chrome.captionBand
    }
    Label {
        id: captionLabel
        Accessible.role: chrome.sectionHeading ? Accessible.Heading : Accessible.StaticText
        // Keep width independent of x when crossing the centred/section breakpoint.
        readonly property int sectionInset: chrome.sidebarSize.width + 24 + chrome.sectionLeadingWidth
        readonly property int stackedInset: 10
        x: chrome.stackedCaption ? stackedInset : chrome.sectionHeading ? sectionInset
            : chrome.compactCaption ? dragZone.x : (parent.width - width) / 2
        anchors.verticalCenter: parent.verticalCenter
        anchors.verticalCenterOffset: chrome.stackedCaption ? (parent.height - chrome.captionBand) / 2 - 2 : 0
        width: chrome.stackedCaption ? parent.width - 2 * stackedInset : chrome.sectionHeading ? Math.max(0, parent.width - sectionInset - 24)
            : chrome.compactCaption ? Math.max(0, dragZone.width) : Math.max(0, parent.width - 220)
        text: chrome.displayCaption; textFormat: Text.PlainText
        elide: chrome.stackedCaption ? Text.ElideMiddle : Text.ElideRight
        horizontalAlignment: !chrome.stackedCaption && (chrome.sectionHeading || chrome.compactCaption) ? Text.AlignLeft : Text.AlignHCenter
        font.weight: Font.DemiBold
        font.pixelSize: chrome.sectionHeading ? chrome.appearance.tokens.font.subtitle : chrome.appearance.tokens.font.body
        color: chrome.captionInk
    }
    component WindowMenuItem: MenuItem {
        id: action
        required property string kind
        property bool expanding: chrome.targetWindow.visibility === Window.Windowed
        readonly property bool selected: enabled && (highlighted || down)
        padding: 0
        implicitHeight: menu?.compactRows ? Math.min(24, Math.floor((chrome.targetWindow.height - 8) / 4))
            : chrome.targetWindow.height < 180 ? 24 : 28
        background: Rectangle {
            radius: chrome.actionRadius(action.menu?.padding ?? 5)
            color: action.selected ? chrome.appearance.tokens.colors.accent : "transparent"
        }
        Accessible.description: contentItem.bindingText
        contentItem: WindowActionContent {
            kind: action.kind
            label: action.text
            selected: action.selected
            expand: action.expanding
            ink: !action.enabled ? chrome.appearance.tokens.colors.disabled
                : selected ? chrome.appearance.tokens.colors.onAccent : chrome.appearance.tokens.colors.text
        }
        hoverEnabled: menu ? menu.pointerNavigation : true
        Keys.onPressed: event => {
            if (menu && menu.handleBoundaryKey(event)) return
            if (!menu?.waitingForOpeningAltRelease) return
            // AT-SPI can deliver the opening Alt press after the shortcut moves focus here.
            if (event.key === Qt.Key_Alt) event.accepted = true
            else menu.waitingForOpeningAltRelease = false
        }
        Keys.onReleased: event => {
            if (menu && event.key === Qt.Key_Alt && !event.isAutoRepeat)
                menu.waitingForOpeningAltRelease = false
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: 2
            z: 1
            radius: 5
            visible: chrome.appearance.highContrast && action.activeFocus && action.highlighted
            color: "transparent"
            border.width: 2
            border.color: chrome.appearance.tokens.colors.onAccent
            Accessible.ignored: true
        }
    }
    Component {
        id: windowMenuComponent
        Menu {
            id: popup
            width: Math.min(220, chrome.targetWindow.width - 12)
            // Keep all four entries visible down to the 88px minimum height.
            readonly property bool compactRows: chrome.targetWindow.height < 4 * 24 + 7 + 2 * (5 + 6)
            padding: compactRows ? 2 : 5
            margins: compactRows ? 2 : 6
            background: MenuSurface { appearance: chrome.appearance }
            property int choices: 0
            property bool keyboardOpening: false
            property bool waitingForOpeningAltRelease: false
            property bool pointerNavigation: true
            property point openingPointer
            function handleBoundaryKey(event) {
                if ((event.key !== Qt.Key_Home && event.key !== Qt.Key_End)
                        || (event.modifiers & ~Qt.KeypadModifier)) return false
                waitingForOpeningAltRelease = false
                focusBoundary(event.key === Qt.Key_End)
                event.accepted = true
                return true
            }
            function focusBoundary(last) {
                const step = last ? -1 : 1
                for (let index = last ? count - 1 : 0; index >= 0 && index < count; index += step) {
                    const item = itemAt(index)
                    if (!item || !item.enabled || !item.visible) continue
                    currentIndex = index
                    item.forceActiveFocus(Qt.TabFocusReason)
                    return
                }
            }
            Connections {
                target: popup.contentItem?.Keys ?? null
                function onPressed(event) { popup.handleBoundaryKey(event) }
            }
            onOpened: {
                contentItem.Accessible.name = qsTr("Window actions")
                if (keyboardOpening) focusBoundary(false)
                else contentItem.forceActiveFocus(Qt.PopupFocusReason)
            }
            onClosed: {
                chrome.windowMenu = null
                popup.destroy()
            }
            WindowMenuItem {
                kind: "fill"
                readonly property bool tiled: (popup.choices & 16) !== 0
                expanding: !tiled && chrome.targetWindow.visibility !== Window.Maximized
                text: expanding ? qsTr("Fill work area") : qsTr("Restore size")
                enabled: chrome.fillEnabled
                onTriggered: tiled ? chrome.appearance.windowLayout(chrome.targetWindow, 16) : chrome.zoom()
            }
            WindowMenuItem {
                kind: "center"
                text: qsTr("Center")
                expanding: false
                visible: (popup.choices & 512) !== 0 && chrome.targetWindow.height >= 150
                enabled: visible && !chrome.modalBlocked
                height: visible ? implicitHeight : 0
                onTriggered: chrome.appearance.windowLayout(chrome.targetWindow, 512)
            }
            WindowMenuItem {
                kind: "fullscreen"
                expanding: chrome.targetWindow.visibility !== Window.FullScreen
                text: expanding ? qsTr("Enter fullscreen") : qsTr("Exit fullscreen")
                enabled: chrome.fullscreenEnabled
                onTriggered: chrome.fullscreen()
            }
            WindowMenuItem { kind: "minimize"; text: qsTr("Minimize"); enabled: minimizeControl.enabled; onTriggered: chrome.targetWindow.showMinimized() }
            MenuSeparator {
                enabled: false
                visible: !popup.compactRows
                height: visible ? implicitHeight : 0
                padding: 3
                contentItem: Rectangle { implicitHeight: 1; color: chrome.appearance.tokens.colors.border }
            }
            WindowMenuItem { kind: "close"; text: qsTr("Close"); enabled: closeControl.enabled; onTriggered: chrome.targetWindow.close() }
        }
    }
}
