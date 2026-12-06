import QtQuick
import QtQuick.Controls
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: root
    required property var bridge
    title: "Luma Desktop Items"
    transientParent: null
    flags: Qt.FramelessWindowHint
    width: Math.max(1, bridge.outputWidth)
    height: Math.max(1, bridge.outputHeight)
    color: "transparent"
    visible: bridge.ready && (items.count > 0 || desktopItems.message.length > 0)
    property string selected: ""
    property string selectedIdentity: ""
    property bool selectedIdentityUnique: false
    property int selectedIndex: 0
    property int activationKey: 0
    property string activationOperation: ""
    property string activationItem: ""
    property string activationRevision: ""
    property string namePrefix: ""
    property string copyNotice: ""

    Timer {
        id: nameTimeout
        interval: 1000
        onTriggered: root.namePrefix = ""
    }
    Timer {
        id: copyTimeout
        interval: 3000
        onTriggered: root.copyNotice = ""
    }

    Component.onCompleted: bridge.bindPanelRoot(root)

    function clearNamePrefix() {
        namePrefix = ""
        nameTimeout.stop()
    }
    function startItemDrag(item, uri, revision) {
        if (items.Drag.active || itemMenu.visible || uri !== item.modelData.uri) return
        const payload = desktopItems.dragPayload(uri, revision)
        if (!payload["text/uri-list"]) return
        clearNamePrefix()
        rememberItem(item.modelData, item.index)
        items.Drag.mimeData = payload
        items.Drag.active = true
    }
    function showCopyNotice(message) {
        if (!message.length) return
        copyNotice = message
        status.Accessible.announce(message, Accessible.Polite)
        copyTimeout.restart()
    }
    function openItemMenu(item, position, revision, trigger, press, release) {
        if (revision !== desktopItems.revision || itemMenu.visible) {
            bridge.releasePopupCapture(press)
            bridge.releasePopupCapture(release)
            return
        }
        if (!bridge.beginPopupInput(itemMenu, trigger, press, release)) return
        rememberItem(item.modelData, item.index)
        clearNamePrefix()
        itemMenu.uri = item.modelData.uri
        itemMenu.revision = revision
        itemMenu.parentPosition = Qt.point(Math.max(0, Math.min(root.width - itemMenu.width, position.x)),
                                          Math.max(0, Math.min(root.height - itemMenu.height, position.y)))
        itemMenu.open()
    }
    function jumpToName(event) {
        if (!event.text.trim()) return false
        if (event.isAutoRepeat) return true
        let prefix = namePrefix + event.text
        let match = desktopItems.findNamePrefix(prefix, items.currentIndex, namePrefix !== "")
        if (match < 0 && namePrefix.toLowerCase() === event.text.toLowerCase()) {
            prefix = event.text
            match = desktopItems.findNamePrefix(prefix, items.currentIndex, false)
        }
        if (match >= 0) {
            namePrefix = prefix
            selectIndex(match)
        }
        if (namePrefix) nameTimeout.restart()
        return true
    }

    function record() {
        desktopItems.setInputRegion(root, items.x, items.y, items.width, items.height)
        if (!root.visible) return
        const rows = []
        const focused = bridge.panelRootFocused(root)
        for (const child of items.contentItem.children) {
            if (child.objectName !== "desktop-item") continue
            const point = child.mapToItem(root.contentItem, 0, 0)
            if (point.y < items.y || point.y + child.height > items.y + items.height) continue
            rows.push({name: child.text, x: point.x, y: point.y, width: child.width, height: child.height,
                focused: focused && child.activeFocus})
        }
        bridge.recordDesktopItemsUi({rows: rows, count: items.count, selected: root.selected,
                                     native_focused: focused, drag_active: items.Drag.active})
    }
    function gridResized() {
        if (bridge.panelRootFocused(root) && items.currentIndex >= 0 && items.currentIndex < items.count) {
            items.forceLayout()
            items.positionViewAtIndex(items.currentIndex, GridView.Contain)
        }
        record()
    }
    function rememberItem(row, index) {
        activationKey = 0
        selected = row.uri
        selectedIdentity = row.identity
        selectedIdentityUnique = row.unique_identity
        selectedIndex = index
        items.currentIndex = index
    }
    function selectIndex(index) {
        if (index < 0 || index >= items.count) return
        const row = items.model[index]
        if (!row) return
        rememberItem(row, index)
        items.positionViewAtIndex(index, GridView.Contain)
        items.forceActiveFocus(Qt.TabFocusReason)
        Qt.callLater(root.record)
    }
    function focusSelected() {
        const focused = bridge.panelRootFocused(root)
        if (!items.count || (!focused && !selected)) return
        let index = items.model.findIndex(row => row.uri === selected && row.identity === selectedIdentity)
        // Follow a rename only when the same entry was unambiguous in both listings.
        if (index < 0 && selectedIdentityUnique)
            index = items.model.findIndex(row => row.identity === selectedIdentity && row.unique_identity)
        if (index < 0) index = Math.min(selectedIndex, items.count - 1)
        if (focused) selectIndex(index)
        else rememberItem(items.model[index], index)
    }
    function navigate(event) {
        if (!bridge.panelRootFocused(root) || items.count === 0
                || (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) return
        const index = items.currentIndex
        const column = index % Math.max(1, items.columns)
        let next = index
        switch (event.key) {
        case Qt.Key_Left: if (column < items.columns - 1) next++; break
        case Qt.Key_Right: if (column > 0) next--; break
        case Qt.Key_Up: next -= items.columns; break
        case Qt.Key_Down: next += items.columns; break
        case Qt.Key_PageUp:
        case Qt.Key_PageDown:
            const rowsPerPage = Math.max(1, Math.floor(items.height / items.cellHeight))
            const distance = rowsPerPage * items.columns
            next = Math.max(0, Math.min(items.count - 1,
                index + (event.key === Qt.Key_PageUp ? -distance : distance)))
            break
        case Qt.Key_Home: next = 0; break
        case Qt.Key_End: next = items.count - 1; break
        case Qt.Key_Tab:
        case Qt.Key_Backtab:
            const step = event.key === Qt.Key_Backtab || (event.modifiers & Qt.ShiftModifier) ? -1 : 1
            next = (index + step + items.count) % items.count
            break
        default:
            event.accepted = jumpToName(event)
            return
        }
        clearNamePrefix()
        event.accepted = true
        selectIndex(next)
    }
    onVisibleChanged: {
        if (visible) Qt.callLater(record)
        else bridge.recordDesktopItemsUi({rows: [], count: 0})
    }
    onActiveChanged: if (!active) {
        clearNamePrefix()
        copyNotice = ""
    }
    onSelectedChanged: Qt.callLater(record)
    Connections {
        target: bridge
        function onPanelRootEntered(window) {
            if (window === root) {
                root.clearNamePrefix()
                root.focusSelected()
            }
        }
    }
    Connections {
        target: desktopItems
        function onChanged() {
            itemMenu.close()
            root.clearNamePrefix()
            Qt.callLater(root.focusSelected)
            Qt.callLater(root.record)
        }
    }
    GridView {
        id: items
        anchors.right: parent.right
        anchors.rightMargin: 12
        y: 42
        cellWidth: 106
        cellHeight: 86
        readonly property int maxColumns: Math.max(1, Math.min(3, Math.floor((root.width - 24) / cellWidth)))
        readonly property int visibleRows: Math.max(1, Math.floor((root.height - y - 100) / cellHeight))
        readonly property int columns: Math.min(maxColumns, Math.ceil(count / visibleRows))
        width: Math.min(root.width, columns * cellWidth)
        height: Math.min(visibleRows, Math.ceil(count / Math.max(1, columns))) * cellHeight
        clip: true
        layoutDirection: Qt.RightToLeft
        boundsBehavior: Flickable.StopAtBounds
        keyNavigationEnabled: false
        model: desktopItems.rows
        Drag.source: desktopDragSource
        Drag.dragType: Drag.Automatic
        Drag.supportedActions: Qt.CopyAction
        Drag.onActiveChanged: Qt.callLater(root.record)
        Drag.onDragFinished: {
            Drag.active = false
            Drag.mimeData = ({})
        }
        Item { id: desktopDragSource }
        Keys.onPressed: event => root.navigate(event)
        onXChanged: Qt.callLater(root.record)
        onWidthChanged: Qt.callLater(root.gridResized)
        onHeightChanged: Qt.callLater(root.gridResized)
        onContentYChanged: Qt.callLater(root.record)
        delegate: AbstractButton {
            id: item
            required property int index
            required property var modelData
            objectName: "desktop-item"
            width: items.cellWidth
            height: items.cellHeight
            focusPolicy: Qt.StrongFocus
            focus: GridView.isCurrentItem
            topPadding: 9
            property bool doubleActivation: false
            property string dragRevision: ""
            property string dragUri: ""
            text: modelData.name
            Accessible.name: text
            Accessible.role: Accessible.Button
            Accessible.onPressAction: desktopItems.openAccessible(modelData.uri, root)
            ToolTip.visible: hovered && label.truncated
            ToolTip.text: text
            onPressed: {
                dragRevision = root.bridge.captureInput() ? desktopItems.revision : ""
                dragUri = modelData.uri
            }
            onClicked: {
                root.clearNamePrefix()
                root.rememberItem(modelData, index)
            }
            onDoubleClicked: doubleActivation = true
            onReleased: {
                if (doubleActivation) desktopItems.open(modelData.uri, root.bridge.captureInput())
                doubleActivation = false
            }
            onCanceled: doubleActivation = false
            DragHandler {
                target: null
                acceptedButtons: Qt.LeftButton
                acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                acceptedModifiers: Qt.NoModifier
                onActiveChanged: {
                    if (!active) return
                    const revision = item.dragRevision
                    item.dragRevision = ""
                    if (revision.length) root.startItemDrag(item, item.dragUri, revision)
                }
            }
            onActiveFocusChanged: {
                if (!activeFocus) root.activationKey = 0
                Qt.callLater(root.record)
            }
            Keys.onTabPressed: event => root.navigate(event)
            Keys.onBacktabPressed: event => root.navigate(event)
            function openKeyboardMenu(event) {
                event.accepted = true
                if (event.isAutoRepeat || !root.bridge.panelRootFocused(root)) return
                root.openItemMenu(item, item.mapToItem(root.contentItem, item.width/2, item.height/2),
                                  desktopItems.revision, 1, root.bridge.capturePopupInput(), "")
            }
            Keys.onMenuPressed: event => item.openKeyboardMenu(event)
            TapHandler {
                id: menuTap
                acceptedButtons: Qt.RightButton
                property string press: ""
                property string revision: ""
                function cancelPress() {
                    root.bridge.releasePopupCapture(press)
                    press = ""
                }
                onPressedChanged: {
                    if (pressed) {
                        cancelPress()
                        revision = desktopItems.revision
                        press = root.bridge.capturePopupInput()
                    } else {
                        const capture = press
                        Qt.callLater(function() { root.bridge.releasePopupCapture(capture) })
                    }
                }
                onTapped: point => {
                    const capture = press
                    press = ""
                    root.openItemMenu(item, item.mapToItem(root.contentItem, point.position),
                                      revision, 4, capture, root.bridge.capturePopupInput())
                }
                onCanceled: cancelPress()
                Component.onDestruction: cancelPress()
            }
            Keys.onPressed: event => {
                if (event.key === Qt.Key_F10 && event.modifiers === Qt.ShiftModifier) {
                    item.openKeyboardMenu(event)
                    return
                }
                let operation = ""
                if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space)
                    operation = "open"
                else if (event.key === Qt.Key_C && event.modifiers === Qt.ControlModifier)
                    operation = "file"
                else if (event.key === Qt.Key_X && event.modifiers === Qt.ControlModifier)
                    operation = "cut"
                else if (event.key === Qt.Key_C && event.modifiers === (Qt.ControlModifier | Qt.ShiftModifier))
                    operation = "path"
                else if (event.key === Qt.Key_C && event.modifiers === (Qt.ControlModifier | Qt.AltModifier))
                    operation = "url"
                if (!operation) return
                root.clearNamePrefix()
                event.accepted = true
                if (!event.isAutoRepeat && root.bridge.panelRootFocused(root) && root.bridge.captureInput()) {
                    root.activationKey = event.key
                    root.activationOperation = operation
                    root.activationItem = modelData.uri
                    root.activationRevision = desktopItems.revision
                }
            }
            Keys.onReleased: event => {
                if (event.key !== root.activationKey && event.key !== Qt.Key_Return
                        && event.key !== Qt.Key_Enter && event.key !== Qt.Key_Space) return
                event.accepted = true
                if (event.isAutoRepeat || root.activationKey !== event.key) return
                root.activationKey = 0
                if (root.activationItem === modelData.uri && root.activationRevision === desktopItems.revision
                        && root.bridge.panelRootFocused(root)) {
                    const receipt = root.bridge.captureInput()
                    if (root.activationOperation === "open")
                        desktopItems.open(modelData.uri, receipt)
                    else
                        root.showCopyNotice(desktopItems.copyItem(modelData.uri, root, root.activationOperation, receipt))
                }
            }
            onTextChanged: Qt.callLater(root.record)
            Component.onCompleted: Qt.callLater(root.record)
            background: Rectangle {
                anchors.margins: 3
                radius: theme.tokens.radius.medium
                color: root.selected === item.modelData.uri ? theme.tokens.colors.selection
                       : item.hovered ? theme.tokens.colors.panel : "transparent"
                border.width: item.activeFocus ? 2 : 0
                border.color: theme.tokens.colors.focus
            }
            contentItem: Column {
                spacing: 5
                Luma.PlatformIcon {
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 36
                    height: 36
                    source: item.modelData.folder ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                }
                Label {
                    id: label
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: parent.width - 6
                    horizontalAlignment: Text.AlignHCenter
                    padding: 3
                    elide: Text.ElideRight
                    text: item.text
                    textFormat: Text.PlainText
                    color: theme.tokens.colors.text
                    background: Rectangle { color: theme.tokens.colors.panel; radius: 3 }
                }
            }
        }
    }
    Popup {
        id: itemMenu
        parent: root.contentItem
        popupType: Popup.Window
        property bool explicitPosition: true
        property point parentPosition: Qt.point(0, 0)
        property string uri: ""
        property string revision: ""
        width: 216
        padding: 6
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        x: parentPosition.x
        y: parentPosition.y
        function copy(action, kind) {
            const message = desktopItems.copyMenuItem(uri, itemMenu, action, kind, root.bridge.captureInput())
            if (!message.length) return
            root.showCopyNotice(message)
            close()
        }
        function openLocation(action, reveal) {
            if (desktopItems.openMenuItem(uri, itemMenu, action, root.bridge.captureInput(), reveal)) close()
        }
        Component.onCompleted: root.bridge.registerPopup(itemMenu)
        onOpened: openAction.forceActiveFocus(Qt.PopupFocusReason)
        background: Rectangle {
            color: theme.tokens.colors.panel
            radius: theme.tokens.radius.medium
        }
        contentItem: Column {
            ItemMenuAction {
                id: openAction
                text: "Open…"
                KeyNavigation.up: cutAction
                KeyNavigation.down: pathAction
                onInvoked: itemMenu.openLocation(openAction, false)
            }
            ItemMenuAction {
                id: pathAction
                text: "Copy Path"
                KeyNavigation.up: openAction
                KeyNavigation.down: urlAction
                onInvoked: itemMenu.copy(pathAction, "path")
            }
            ItemMenuAction {
                id: urlAction
                text: "Copy File URL"
                KeyNavigation.up: pathAction
                KeyNavigation.down: copyAction
                onInvoked: itemMenu.copy(urlAction, "url")
            }
            ItemMenuAction {
                id: copyAction
                text: "Copy Item"
                KeyNavigation.up: urlAction
                KeyNavigation.down: revealAction
                onInvoked: itemMenu.copy(copyAction, "file")
            }
            ItemMenuAction {
                id: revealAction
                text: "Show in Files…"
                KeyNavigation.up: copyAction
                KeyNavigation.down: cutAction
                onInvoked: itemMenu.openLocation(revealAction, true)
            }
            ItemMenuAction {
                id: cutAction
                text: "Cut Item"
                KeyNavigation.up: revealAction
                KeyNavigation.down: openAction
                onInvoked: itemMenu.copy(cutAction, "cut")
            }
        }
    }
    component ItemMenuAction: Button {
        id: action
        signal invoked()
        property int enterKey: 0
        width: itemMenu.availableWidth
        height: 36
        palette: Luma.ControlPalette { appearance: theme }
        focusPolicy: Qt.StrongFocus
        Accessible.role: Accessible.MenuItem
        function activate() {
            if (itemMenu.revision === desktopItems.revision) invoked()
        }
        onClicked: activate()
        onActiveFocusChanged: if (!activeFocus) enterKey = 0
        Keys.onPressed: event => {
            if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
            event.accepted = true
            if (!event.isAutoRepeat && root.bridge.captureInput()) enterKey = event.key
        }
        Keys.onReleased: event => {
            if (event.isAutoRepeat || enterKey !== event.key) return
            event.accepted = true
            enterKey = 0
            activate()
        }
    }
    Label {
        id: status
        anchors.top: items.bottom
        anchors.right: items.right
        width: Math.min(300, root.width - 24)
        visible: text.length > 0
        text: root.copyNotice || desktopItems.message
        Accessible.name: text
        textFormat: Text.PlainText
        wrapMode: Text.WordWrap
        padding: 6
        color: theme.tokens.colors.text
        background: Rectangle { color: theme.tokens.colors.panel; radius: 4 }
    }
}
