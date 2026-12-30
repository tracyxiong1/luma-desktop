import QtQuick
import QtQuick.Controls
import QtQuick.Shapes as Shapes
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
    // These describe filename suffixes only. Never open a file to decorate it.
    readonly property var fileKinds: ({
        TXT: "text", LOG: "text", MD: "text", PDF: "pdf",
        DOC: "document", DOCX: "document", ODT: "document",
        CSV: "sheet", XLS: "sheet", XLSX: "sheet", ODS: "sheet",
        PPT: "slides", PPTX: "slides", ODP: "slides",
        PNG: "image", JPG: "image", JPEG: "image", SVG: "image",
        WEBP: "image", GIF: "image", HEIC: "image",
        MP3: "audio", WAV: "audio", MP4: "video", MOV: "video",
        ZIP: "archive", TAR: "archive", GZ: "archive", XZ: "archive"
    })
    readonly property var kindColors: ({
        text: "#475a76", pdf: "#be3540", document: "#235eb8", sheet: "#127554",
        slides: "#b74a19", image: "#7044b8", audio: "#aa3062", video: "#aa3062", archive: "#785229"
    })
    function suffix(name) {
        const dot = name.lastIndexOf(".")
        if (dot <= 0 || name.length - dot > 5) return ""
        const tail = name.slice(dot + 1)
        return /^[A-Za-z0-9]+$/.test(tail) && fileKinds[tail.toUpperCase()] ? tail.toUpperCase() : ""
    }
    // Keep the selection emphasized while its own context menu has focus.
    readonly property bool subduedSelection: !active && !itemMenu.visible && !theme.highContrast
    property string selected: ""
    property string selectedIdentity: ""
    property bool selectedIdentityUnique: false
    property int selectedIndex: 0
    property var selectionRows: []
    property var selectionAnchor: null
    readonly property var selectionKeys: new Set(selectionRows.map(root.itemKey))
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
        if (revision !== desktopItems.revision) return
        if (!isSelected(item.modelData)) chooseRow(item.modelData, item.index, Qt.NoModifier)
        const payload = desktopItems.dragPayload(selectedUris(), revision)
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
        if (isSelected(item.modelData)) rememberItem(item.modelData, item.index)
        else chooseRow(item.modelData, item.index, Qt.NoModifier)
        clearNamePrefix()
        itemMenu.uri = item.modelData.uri
        itemMenu.uris = selectedUris()
        itemMenu.revision = revision
        const dock = bridge.dockGeometry
        const bottom = dock.visible && bridge.dockPosition === "bottom" ? dock.y - 6 : root.height
        const left = dock.visible && bridge.dockPosition === "left" ? dock.x + dock.width + 6 : 0
        const right = dock.visible && bridge.dockPosition === "right" ? dock.x - 6 : root.width
        let x = position.x
        if (trigger === 1) {
            // Keyboard menus leave the selected icon and caption visible.
            const before = position.x - item.width / 2 - itemMenu.width - 4
            const after = position.x + item.width / 2 + 4
            if (before >= left) x = before
            else if (after + itemMenu.width <= right) x = after
        }
        itemMenu.parentPosition = Qt.point(Math.max(0, Math.min(root.width - itemMenu.width,
                                              Math.max(left, Math.min(right - itemMenu.width, x)))),
                                          Math.max(0, Math.min(bottom - itemMenu.height, position.y)))
        itemMenu.openingPointer = bridge.popupCursorPosition()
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
                caption_lines: child.caption.lineCount, caption_truncated: child.caption.truncated,
                caption_bottom: child.caption.mapToItem(child, 0, child.caption.height).y,
                selected: isSelected(child.modelData), focused: focused && child.activeFocus})
        }
        bridge.recordDesktopItemsUi({rows: rows, count: items.count, selected: root.selected,
                                     selection: selectedUris(),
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
    function selectionSnapshot(row) {
        return {uri: row.uri, identity: row.identity, unique_identity: row.unique_identity}
    }
    function itemKey(row) {
        return row.uri + " " + row.identity
    }
    function isSelected(row) {
        return selectionKeys.has(itemKey(row))
    }
    function selectedUris() {
        return items.model.filter(row => isSelected(row)).map(row => row.uri)
    }
    function replaceSelection(rows) {
        if (rows.length === selectionRows.length
                && rows.every((row, index) => itemKey(row) === itemKey(selectionRows[index])
                    && row.unique_identity === selectionRows[index].unique_identity)) return
        activationKey = 0
        // Grid model entries are live Qt references. Snapshot the original URI and
        // identity so a replacement cannot silently inherit the selection.
        selectionRows = rows.map(root.selectionSnapshot)
    }
    function matchingIndex(row) {
        if (!row) return -1
        const index = items.model.findIndex(item => itemKey(item) === itemKey(row))
        if (index >= 0 || !row.unique_identity) return index
        // A rename follows the inode only when both listings identify one name.
        return items.model.findIndex(item => item.identity === row.identity && item.unique_identity)
    }
    function chooseRow(row, index, modifiers) {
        if (modifiers & Qt.ShiftModifier) {
            const anchor = matchingIndex(selectionAnchor)
            const start = anchor >= 0 ? anchor : Math.max(0, items.currentIndex)
            const range = items.model.slice(Math.min(start, index), Math.max(start, index) + 1)
            replaceSelection(modifiers & Qt.ControlModifier
                ? selectionRows.concat(range.filter(item => !isSelected(item))) : range)
        } else {
            selectionAnchor = selectionSnapshot(row)
            replaceSelection(modifiers & Qt.ControlModifier
                ? (isSelected(row) ? selectionRows.filter(item => itemKey(item) !== itemKey(row))
                                   : selectionRows.concat([row]))
                : [row])
        }
        rememberItem(row, index)
    }
    function selectIndex(index, modifiers = Qt.NoModifier, preserveSelection = false) {
        if (index < 0 || index >= items.count) return
        const row = items.model[index]
        if (!row) return
        if (preserveSelection) rememberItem(row, index)
        else chooseRow(row, index, modifiers)
        items.positionViewAtIndex(index, GridView.Contain)
        items.forceActiveFocus(Qt.TabFocusReason)
        Qt.callLater(root.record)
    }
    function focusSelected() {
        const focused = bridge.panelRootFocused(root)
        if (!items.count) {
            replaceSelection([])
            selected = ""
            selectionAnchor = null
            return
        }
        if (!focused && !selected) return
        let index = matchingIndex({uri: selected, identity: selectedIdentity, unique_identity: selectedIdentityUnique})
        if (index < 0) index = Math.min(selectedIndex, items.count - 1)
        const anchor = matchingIndex(selectionAnchor)
        selectionAnchor = anchor >= 0 ? selectionSnapshot(items.model[anchor]) : null
        const retained = selectionRows.map(row => matchingIndex(row)).filter(value => value >= 0)
        if (!selected || (selectionRows.length === 1 && !retained.length)) {
            selectionAnchor = selectionSnapshot(items.model[index])
            replaceSelection([selectionAnchor])
        } else {
            replaceSelection(Array.from(new Set(retained), value => items.model[value]))
        }
        if (focused) selectIndex(index, Qt.NoModifier, true)
        else rememberItem(items.model[index], index)
    }
    function navigate(event) {
        if (!bridge.panelRootFocused(root) || items.count === 0
                || (event.modifiers & (Qt.AltModifier | Qt.MetaModifier))) return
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
            if (event.modifiers & Qt.ControlModifier) return
            const step = event.key === Qt.Key_Backtab || (event.modifiers & Qt.ShiftModifier) ? -1 : 1
            next = (index + step + items.count) % items.count
            break
        default:
            if (!(event.modifiers & Qt.ControlModifier)) event.accepted = jumpToName(event)
            return
        }
        clearNamePrefix()
        event.accepted = true
        const tab = event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab
        const modifiers = tab ? Qt.NoModifier : event.modifiers
        selectIndex(next, modifiers, (modifiers & (Qt.ControlModifier | Qt.ShiftModifier)) === Qt.ControlModifier)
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
    onSelectionRowsChanged: Qt.callLater(record)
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
        readonly property bool sideDock: bridge.dockPosition !== "bottom"
        // The position can change before the Dock has its new orientation.
        // Its thickness stays on the short axis throughout the transition.
        readonly property int sideInset: sideDock
            ? Math.min(bridge.dockGeometry.width, bridge.dockGeometry.height) + 16 : 0
        readonly property int usableHeight: root.height - y - (sideDock ? 2 : 100)
        anchors.rightMargin: 12 + (bridge.dockPosition === "right" ? sideInset : 0)
        y: 42
        cellWidth: 106
        // Keep the compact pitch when two full-height rows would not fit.
        readonly property bool multiline: usableHeight >= 2 * 108
        cellHeight: multiline ? 108 : 86
        readonly property int maxColumns: Math.max(1, Math.min(3, Math.floor((root.width - 24 - sideInset) / cellWidth)))
        readonly property int visibleRows: Math.max(1, Math.floor(usableHeight / cellHeight))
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
            readonly property alias caption: label
            width: items.cellWidth
            height: items.cellHeight
            focusPolicy: Qt.StrongFocus
            focus: GridView.isCurrentItem
            topPadding: 4
            hoverEnabled: true
            readonly property bool chosen: root.isSelected(modelData)
            property bool doubleActivation: false
            property string dragRevision: ""
            property string dragUri: ""
            property int pressModifiers: Qt.NoModifier
            text: modelData.name
            Accessible.name: text
            Accessible.role: Accessible.Button
            Accessible.selected: root.isSelected(modelData)
            Accessible.onPressAction: desktopItems.openAccessible(modelData.uri, root)
            ToolTip.visible: hovered && label.truncated
            ToolTip.text: text
            onPressed: {
                dragRevision = root.bridge.captureInput() ? desktopItems.revision : ""
                dragUri = modelData.uri
            }
            onClicked: {
                root.clearNamePrefix()
                root.chooseRow(modelData, index, pressModifiers)
            }
            onDoubleClicked: doubleActivation = true
            onReleased: {
                if (doubleActivation) {
                    if (pressModifiers === Qt.NoModifier)
                        desktopItems.open(modelData.uri, root.bridge.captureInput())
                    else
                        root.chooseRow(modelData, index, pressModifiers)
                }
                doubleActivation = false
            }
            onCanceled: doubleActivation = false
            PointHandler {
                acceptedButtons: Qt.LeftButton
                onActiveChanged: if (active) item.pressModifiers = point.modifiers
            }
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
                const primary = event.modifiers === Qt.ControlModifier || event.modifiers === Qt.MetaModifier
                if ((primary && event.key === Qt.Key_A)
                        || (event.modifiers === Qt.ControlModifier && event.key === Qt.Key_Space)) {
                    event.accepted = true
                    if (event.isAutoRepeat || !root.bridge.panelRootFocused(root)) return
                    root.clearNamePrefix()
                    if (event.key === Qt.Key_Space) root.chooseRow(modelData, index, Qt.ControlModifier)
                    else root.replaceSelection(items.model.slice())
                    return
                }
                let operation = ""
                if (event.modifiers === Qt.NoModifier
                        && (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space))
                    operation = "open"
                else if (event.key === Qt.Key_C && primary)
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
                    const uris = root.selectedUris()
                    if (root.activationOperation === "open") {
                        if (uris.length === 1 && uris[0] === modelData.uri) desktopItems.open(modelData.uri, receipt)
                    } else {
                        root.showCopyNotice(desktopItems.copyItems(uris, root, root.activationOperation, receipt))
                    }
                }
            }
            onTextChanged: Qt.callLater(root.record)
            Component.onCompleted: Qt.callLater(root.record)
            background: Rectangle {
                anchors.margins: 3
                radius: theme.tokens.radius.medium
                color: theme.highContrast && item.chosen ? theme.tokens.colors.selection : "transparent"
                border.width: item.activeFocus && (theme.highContrast || item.focusReason !== Qt.MouseFocusReason) ? 2 : 0
                border.color: theme.tokens.colors.focus
            }
            contentItem: Column {
                spacing: 1
                Rectangle {
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 56
                    height: 56
                    radius: 9
                    // Only the artwork moves. Keep the caption and drag target fixed.
                    readonly property bool pressing: item.down && !items.Drag.active
                    scale: pressing && !theme.reduceMotion && !theme.highContrast ? 0.93 : 1
                    Behavior on scale {
                        enabled: !theme.reduceMotion && !theme.highContrast && !items.Drag.active
                        NumberAnimation { duration: 90; easing.type: Easing.OutQuad }
                    }
                    color: theme.highContrast ? "transparent" : pressing ? "#8007182c"
                        : item.chosen ? "#5507182c" : item.hovered ? "#33ffffff" : "transparent"
                    border.width: item.chosen && !theme.highContrast ? 1 : 0
                    border.color: "#80ffffff"
                    Luma.PlatformIcon {
                        anchors.centerIn: parent
                        width: 50
                        height: 50
                        source: item.modelData.folder ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                    }
                    Loader {
                        active: ["image", "sheet", "slides", "audio", "video", "archive"].includes(fileType.kind)
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: 21
                        width: 26
                        height: 14
                        sourceComponent: Item {
                            Canvas {
                                anchors.centerIn: parent
                                width: 52
                                height: 28
                                scale: 0.5
                                readonly property string kind: fileType.kind
                                readonly property bool contrast: theme.highContrast
                                onKindChanged: requestPaint()
                                onContrastChanged: requestPaint()
                                onPaint: {
                                    const p = getContext("2d")
                                    p.reset()
                                    p.scale(2, 2)
                                    p.beginPath()
                                    p.roundedRect(0, 0, 26, 14, 2, 2)
                                    p.clip()
                                    const base = root.kindColors[kind]
                                    const fill = p.createLinearGradient(0, 0, 0, 14)
                                    fill.addColorStop(0, kind === "image" ? "#4a96ec" : Qt.lighter(base, 1.5))
                                    fill.addColorStop(1, kind === "image" ? "#e5cbff" : base)
                                    p.fillStyle = contrast ? "black" : fill
                                    p.fillRect(0, 0, 26, 14)
                                    p.fillStyle = "white"
                                    switch (kind) {
                                    case "image":
                                        p.beginPath()
                                        p.arc(19, 4, 2.25, 0, 2 * Math.PI)
                                        p.fill()
                                        p.fillStyle = contrast ? "white" : "#583999"
                                        p.beginPath()
                                        p.moveTo(0, 12); p.lineTo(8, 4); p.lineTo(15, 11)
                                        p.lineTo(19, 8); p.lineTo(26, 13); p.lineTo(26, 14)
                                        p.lineTo(0, 14); p.closePath(); p.fill()
                                        break
                                    case "sheet":
                                        for (const x of [8, 17]) p.fillRect(x, 0, 1, 14)
                                        for (const y of [4, 9]) p.fillRect(0, y, 26, 1)
                                        break
                                    case "slides":
                                        for (let i = 0; i < 3; ++i)
                                            p.fillRect(5 + 6*i, 8 - 3*i, 4, 4 + 3*i)
                                        break
                                    case "audio":
                                        for (const [i, h] of [4, 8, 12, 6, 10, 4].entries())
                                            p.fillRect(4 + 3*i, 7 - h/2, 2, h)
                                        break
                                    case "video":
                                        p.beginPath()
                                        p.moveTo(10, 2); p.lineTo(18, 7); p.lineTo(10, 12)
                                        p.closePath(); p.fill()
                                        break
                                    case "archive":
                                        for (let i = 0; i < 7; ++i)
                                            p.fillRect(i % 2 ? 10 : 13, i*2, 3, 2)
                                        break
                                    }
                                }
                            }
                        }
                    }
                    Rectangle {
                        id: fileType
                        readonly property string kind: root.fileKinds[suffix] ?? ""
                        readonly property string suffix: item.modelData.folder ? "" : root.suffix(item.text)
                        visible: suffix.length > 0
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: 36
                        width: 32
                        height: 14
                        radius: 3
                        color: theme.highContrast ? "black" : root.kindColors[kind] ?? "transparent"
                        border.width: theme.highContrast ? 1 : 0
                        border.color: "white"
                        Text {
                            anchors.centerIn: parent
                            text: fileType.suffix
                            color: "white"
                            font.pixelSize: 9
                            font.weight: Font.Bold
                            Accessible.ignored: true
                        }
                    }
                }
                Label {
                    id: label
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: Math.min(parent.width - 6, implicitWidth)
                    horizontalAlignment: Text.AlignHCenter
                    leftPadding: 4
                    rightPadding: 4
                    topPadding: 2
                    bottomPadding: 2
                    font.weight: Font.DemiBold
                    style: item.chosen || theme.highContrast ? Text.Normal : Text.Outline
                    styleColor: "#99041325"
                    maximumLineCount: items.multiline ? 2 : 1
                    wrapMode: items.multiline ? Text.Wrap : Text.NoWrap
                    elide: items.multiline ? Text.ElideRight : Text.ElideMiddle
                    onLineCountChanged: Qt.callLater(root.record)
                    onTruncatedChanged: Qt.callLater(root.record)
                    text: item.text
                    textFormat: Text.PlainText
                    color: item.chosen ? (root.subduedSelection ? "white" : theme.tokens.colors.onAccent)
                        : theme.highContrast ? theme.tokens.colors.text : "white"
                    background: Item {
                        Rectangle {
                            // Preserve the full wrapping width and fit the longest line.
                            anchors.horizontalCenter: parent.horizontalCenter
                            height: parent.height
                            width: Math.min(parent.width, Math.ceil(label.contentWidth) + label.leftPadding + label.rightPadding)
                            color: item.chosen ? (root.subduedSelection ? "#55565a" : theme.tokens.colors.accent)
                                : theme.highContrast ? theme.tokens.colors.panel : "transparent"
                            radius: 4
                        }
                    }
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
        property point openingPointer
        readonly property bool trackNativePointer: true
        readonly property bool trackNativeEnter: true
        readonly property var nativeMenuWindow: contentItem.Window.window
        Connections {
            target: root.bridge
            function onPopupPointerMoved(popup, x, y, held) {
                if (popup !== itemMenu || !itemMenu.opened || held) return
                if (Math.round(x) === itemMenu.openingPointer.x && Math.round(y) === itemMenu.openingPointer.y) return
                itemMenu.openingPointer = Qt.point(-1, -1)
                for (const row of itemMenu.contentItem.children) {
                    if (row.enabled && row.contains(row.mapFromGlobal(x, y))) {
                        row.forceActiveFocus(Qt.MouseFocusReason)
                        break
                    }
                }
            }
        }
        property string uri: ""
        property var uris: []
        property string revision: ""
        width: Math.min(root.width, theme.highContrast ? 298 : 260)
        padding: 6
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        x: parentPosition.x
        y: parentPosition.y
        function copy(action, kind) {
            const message = desktopItems.copyMenuItems(uris, itemMenu, action, kind, root.bridge.captureInput())
            if (!message.length) return
            root.showCopyNotice(message)
            close()
        }
        function openLocation(action, reveal) {
            if (desktopItems.openMenuItem(uri, itemMenu, action, root.bridge.captureInput(), reveal)) close()
        }
        Component.onCompleted: root.bridge.registerPopup(itemMenu)
        onOpened: (openAction.enabled ? openAction : copyAction).forceActiveFocus(Qt.PopupFocusReason)
        background: PopupBackdrop { appearance: theme; desktopMenu: true }
        contentItem: Column {
            ItemMenuAction {
                id: openAction
                symbol: "M2 13 V4 Q2 3 3 3 H7 L9 5 H15 V8 M2 14 L5 8 H17 L14 15 H2 Z"
                bindingText: "↵"
                text: qsTr("Open…")
                enabled: itemMenu.uris.length === 1
                KeyNavigation.up: cutAction
                KeyNavigation.down: pathAction
                onInvoked: itemMenu.openLocation(openAction, false)
            }
            ItemMenuAction {
                id: pathAction
                symbol: "M6 3 H2 V15 H6 M12 3 H16 V15 H12 M11 2 L7 16"
                bindingText: "Ctrl+Shift+C"
                text: itemMenu.uris.length > 1 ? qsTr("Copy Paths") : qsTr("Copy Path")
                KeyNavigation.up: openAction
                KeyNavigation.down: urlAction
                onInvoked: itemMenu.copy(pathAction, "path")
            }
            ItemMenuAction {
                id: urlAction
                symbol: "M7 6 L10 3 A3.5 3.5 0 0 1 15 8 L12 11 M11 12 L8 15 A3.5 3.5 0 0 1 3 10 L6 7 M6 12 L12 6"
                bindingText: "Ctrl+Alt+C"
                text: itemMenu.uris.length > 1 ? qsTr("Copy File URLs") : qsTr("Copy File URL")
                KeyNavigation.up: pathAction
                KeyNavigation.down: copyAction
                onInvoked: itemMenu.copy(urlAction, "url")
            }
            ItemMenuAction {
                id: copyAction
                symbol: "M6 6 H16 V16 H6 Z M3 12 H2 V2 H12 V3"
                bindingText: "Ctrl+C"
                text: itemMenu.uris.length > 1 ? qsTr("Copy Items") : qsTr("Copy Item")
                KeyNavigation.up: urlAction
                KeyNavigation.down: revealAction
                onInvoked: itemMenu.copy(copyAction, "file")
            }
            ItemMenuAction {
                id: revealAction
                symbol: "M12 7.5 A5 5 0 1 1 2 7.5 A5 5 0 1 1 12 7.5 M11 11 L16 16"
                text: qsTr("Show in Files…")
                enabled: itemMenu.uris.length === 1
                KeyNavigation.up: copyAction
                KeyNavigation.down: cutAction
                onInvoked: itemMenu.openLocation(revealAction, true)
            }
            ItemMenuAction {
                id: cutAction
                symbol: "M7 5 A2.5 2.5 0 1 1 2 5 A2.5 2.5 0 1 1 7 5 M7 13 A2.5 2.5 0 1 1 2 13 A2.5 2.5 0 1 1 7 13 M6.5 6.5 L16 15 M6.5 11.5 L16 3"
                bindingText: "Ctrl+X"
                text: itemMenu.uris.length > 1 ? qsTr("Cut Items") : qsTr("Cut Item")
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
        height: theme.highContrast ? 36 : 32
        required property string symbol
        property string bindingText: ""
        highlighted: enabled && (activeFocus || down)
        readonly property color ink: !enabled ? theme.tokens.colors.disabled
            : highlighted ? theme.menuSelection.ink : theme.tokens.colors.text
        padding: 0
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Accessible.role: Accessible.MenuItem
        Accessible.name: text
        Accessible.description: bindingText
        background: Rectangle {
            radius: 10
            color: action.highlighted ? theme.menuSelection.fill : "transparent"
        }
        contentItem: Item {
            Shapes.Shape {
                x: 10
                anchors.verticalCenter: parent.verticalCenter
                width: 18
                height: 18
                Shapes.ShapePath {
                    strokeColor: action.ink
                    strokeWidth: 1.5
                    capStyle: Shapes.ShapePath.RoundCap
                    joinStyle: Shapes.ShapePath.RoundJoin
                    fillColor: "transparent"
                    PathSvg { path: action.symbol }
                }
            }
            Label {
                x: 36
                anchors.verticalCenter: parent.verticalCenter
                width: Math.max(0, hint.x - x - 6)
                text: action.text
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: action.ink
                font.pixelSize: theme.tokens.font.body
                Accessible.ignored: true
            }
            MenuShortcutLabel {
                id: hint
                anchors.right: parent.right
                anchors.rightMargin: 10
                anchors.verticalCenter: parent.verticalCenter
                shortcut: action.bindingText
                alignKey: true
                color: action.highlighted || !action.enabled ? action.ink : theme.tokens.colors.muted
            }
        }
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
