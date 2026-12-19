import QtQuick
import QtQuick.Window
import QtQuick.Controls

Rectangle {
    id: chrome
    required property var targetWindow
    required property var appearance
    property string caption: targetWindow.title
    property bool modalBlocked: false
    property bool canClose: true
    property bool canMinimize: true
    property bool canFullscreen: true
    property bool filledBeforeFullscreen: false
    property Menu windowMenu: null
    readonly property alias closeButton: closeControl
    readonly property alias minimizeButton: minimizeControl
    readonly property alias fullscreenButton: fullscreenControl
    readonly property alias resizeFrame: resizeHandles
    readonly property bool compactCaption: width < 320
    implicitHeight: 44
    readonly property color tint: appearance.tokens.colors.header
    property bool materialActive: false
    readonly property bool materialRequested: appearance.applicationBlur && !appearance.highContrast
        && !modalBlocked && targetWindow.visible && targetWindow.visibility === Window.Windowed
    readonly property real materialBottom: y + height
    color: Qt.rgba(tint.r, tint.g, tint.b, materialActive ? appearance.tokens.material.titleBarTintAlpha : 1)
    radius: targetWindow.visibility === Window.Windowed ? appearance.tokens.radius.large : 0
    bottomLeftRadius: 0
    bottomRightRadius: 0

    function updateMaterial() {
        const content = targetWindow.contentItem
        const origin = mapToItem(content, 0, 0)
        materialActive = appearance.updateWindowMaterial(targetWindow,
            Math.round(origin.x + content.x), Math.round(origin.y + content.y),
            Math.round(width), Math.round(height), Math.round(radius),
            materialRequested && width > 0 && height > 0)
    }
    Component.onCompleted: Qt.callLater(updateMaterial)
    onWidthChanged: Qt.callLater(updateMaterial)
    onHeightChanged: Qt.callLater(updateMaterial)
    onXChanged: Qt.callLater(updateMaterial)
    onYChanged: Qt.callLater(updateMaterial)
    onRadiusChanged: Qt.callLater(updateMaterial)
    onMaterialRequestedChanged: Qt.callLater(updateMaterial)
    Connections {
        target: chrome.appearance
        function onWindowMaterialChanged() { Qt.callLater(chrome.updateMaterial) }
    }
    WindowResizeFrame {
        id: resizeHandles
        parent: chrome.parent
        targetWindow: chrome.targetWindow
        appearance: chrome.appearance
        modalBlocked: chrome.modalBlocked
    }

    function zoom() {
        if (modalBlocked || !canFullscreen || targetWindow.visibility === Window.FullScreen) return
        if (targetWindow.visibility === Window.Maximized) targetWindow.showNormal()
        else targetWindow.showMaximized()
    }
    function doubleClickTitleBar() {
        if (modalBlocked || targetWindow.visibility === Window.FullScreen) return
        switch (appearance.titleBarDoubleClick) {
        case "none": return
        case "minimize":
            if (canMinimize) targetWindow.showMinimized()
            return
        default: zoom()
        }
    }
    function fullscreen() {
        if (modalBlocked || !canFullscreen) return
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
            hovered: item.hovered, visualFocus: item.visualFocus, name: item.text, fill: String(item.fill),
            symbol: {target: item.symbolMotion.targetValue, progress: item.symbolMotion.value,
                start: item.symbolMotion.startValue, running: item.symbolMotion.running}}
    }
    function diagnostics() {
        const point = dragZone.mapToItem(targetWindow.contentItem, 0, 0)
        const menuOpened = windowMenu !== null && windowMenu.opened
        const selected = menuOpened && windowMenu.currentIndex >= 0
            ? windowMenu.itemAt(windowMenu.currentIndex) : null
        const selectedOrigin = selected ? selected.mapToItem(targetWindow.contentItem, 0, 0) : null
        return {active: targetWindow.active, blocked: modalBlocked, caption: caption, visibility: targetWindow.visibility,
            materialActive: materialActive,
            menuOpened: menuOpened,
            menuSelection: selected ? selected.text : "",
            menuSelectionFocused: selected ? selected.activeFocus : false,
            menuSelectionRect: selected ? {x: selectedOrigin.x + targetWindow.contentItem.x,
                y: selectedOrigin.y + targetWindow.contentItem.y, width: selected.width, height: selected.height} : null,
            height: height, captionWidth: captionLabel.width,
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
    function openWindowMenu(anchor, x, y, keyboard) {
        if (windowMenu) return
        // A new accessible popup and rows let readers distinguish rapid reopenings.
        windowMenu = windowMenuComponent.createObject(chrome, {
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
    Shortcut { sequence: "F11"; enabled: chrome.canFullscreen && !chrome.modalBlocked; onActivated: chrome.fullscreen() }
    Rectangle {
        anchors.bottom: parent.bottom
        width: parent.width
        height: 1
        color: chrome.appearance.tokens.colors.text
        opacity: chrome.appearance.highContrast ? 1 : 0.10
    }
    Item {
        id: controls
        anchors.left: parent.left; anchors.leftMargin: 11
        anchors.verticalCenter: parent.verticalCenter
        width: 63; height: 28
        HoverHandler { id: controlsHover }
        ChromeButton {
            id: closeControl
            x: 0; appearance: chrome.appearance; indicatorColor: appearance.tokens.colors.chromeClose
            text: "Close " + chrome.caption; symbol: "close"
            windowActive: chrome.targetWindow.active; groupHovered: controlsHover.hovered
            enabled: chrome.canClose && !chrome.modalBlocked
            onClicked: chrome.targetWindow.close()
        }
        ChromeButton {
            id: minimizeControl
            x: 21; appearance: chrome.appearance; indicatorColor: appearance.tokens.colors.chromeMinimize
            text: "Minimize " + chrome.caption; symbol: "minimize"
            windowActive: chrome.targetWindow.active; groupHovered: controlsHover.hovered
            enabled: chrome.canMinimize && !chrome.modalBlocked && chrome.targetWindow.visibility !== Window.FullScreen
            onClicked: chrome.targetWindow.showMinimized()
        }
        ChromeButton {
            id: fullscreenControl
            x: 42; appearance: chrome.appearance; indicatorColor: appearance.tokens.colors.chromeFullscreen
            text: (chrome.targetWindow.visibility === Window.FullScreen ? "Exit fullscreen — " : "Enter fullscreen — ") + chrome.caption
            symbol: chrome.targetWindow.visibility === Window.FullScreen ? "restore" : "expand"
            windowActive: chrome.targetWindow.active; groupHovered: controlsHover.hovered
            enabled: chrome.canFullscreen && !chrome.modalBlocked
            onClicked: chrome.fullscreen()
        }
    }
    Item {
        id: dragZone
        anchors.left: controls.right; anchors.leftMargin: 8
        anchors.right: parent.right; anchors.top: parent.top; anchors.bottom: parent.bottom
        anchors.topMargin: resizeHandles.edge
        anchors.rightMargin: resizeHandles.corner
        enabled: !chrome.modalBlocked
        DragHandler {
            target: null; acceptedButtons: Qt.LeftButton
            grabPermissions: PointerHandler.TakeOverForbidden
            enabled: chrome.targetWindow.visibility === Window.Windowed
                  || chrome.targetWindow.visibility === Window.Maximized
            onActiveChanged: if (active) chrome.targetWindow.startSystemMove()
        }
        TapHandler { acceptedButtons: Qt.LeftButton; onDoubleTapped: chrome.doubleClickTitleBar() }
        TapHandler {
            acceptedButtons: Qt.RightButton
            onTapped: point => chrome.openWindowMenu(dragZone, point.position.x, point.position.y, false)
        }
    }
    Label {
        id: captionLabel
        x: chrome.compactCaption ? dragZone.x : (parent.width - width) / 2
        anchors.verticalCenter: parent.verticalCenter
        width: chrome.compactCaption ? Math.max(0, dragZone.width) : Math.max(0, parent.width - 220)
        text: chrome.caption; textFormat: Text.PlainText; elide: Text.ElideRight
        horizontalAlignment: chrome.compactCaption ? Text.AlignLeft : Text.AlignHCenter
        font.weight: Font.DemiBold
        font.pixelSize: chrome.appearance.tokens.font.body
        color: chrome.targetWindow.active ? chrome.appearance.tokens.colors.text : chrome.appearance.tokens.colors.muted
    }
    component WindowMenuItem: MenuItem {
        id: action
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
            Accessible.name: qsTr("Window actions")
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
                if (keyboardOpening) focusBoundary(false)
                else contentItem.forceActiveFocus(Qt.PopupFocusReason)
            }
            onClosed: {
                chrome.windowMenu = null
                popup.destroy()
            }
            WindowMenuItem { text: chrome.targetWindow.visibility === Window.Maximized ? "Restore size" : "Fill work area"; enabled: chrome.canFullscreen && !chrome.modalBlocked && chrome.targetWindow.visibility !== Window.FullScreen; onTriggered: chrome.zoom() }
            WindowMenuItem { text: chrome.targetWindow.visibility === Window.FullScreen ? "Exit fullscreen" : "Enter fullscreen"; enabled: chrome.canFullscreen && !chrome.modalBlocked; onTriggered: chrome.fullscreen() }
            WindowMenuItem { text: "Minimize"; enabled: minimizeControl.enabled; onTriggered: chrome.targetWindow.showMinimized() }
            MenuSeparator { enabled: false }
            WindowMenuItem { text: "Close"; enabled: closeControl.enabled; onTriggered: chrome.targetWindow.close() }
        }
    }
}
