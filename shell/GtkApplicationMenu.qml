import "../ui/Luma" as Luma
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window

Popup {
    id: menu
    required property var bridge
    required property point parentPosition
    required property int bottomLimit
    required property int barHeight
    readonly property bool explicitPosition: true
    property bool keyboardReturn: false
    readonly property bool trackNativePointer: cascade || !!directRoot || keyboardReturn
    readonly property bool trackNativeEnter: keyboardReturn
    readonly property var source: bridge.gtkMenu
    property string originalWindow: ""
    property string originalTopology: ""
    property var path: []
    property var pending: null
    property string labelPrefix: ""
    readonly property bool preparing: pending !== null
    property bool showLoading: false
    property int previewReleases: 0
    // A direct header already identifies the branch. Use its cached layout
    // during AboutToShow, but only make it interactive after preparation.
    readonly property bool previewRoot: !!directRoot && path.length === 0
    readonly property var page: {
        let rows = source.entries
        let title = ""
        let previous = []
        let selected = -1
        for (const step of (previewRoot ? [directRoot] : path)) {
            selected = step.menuId === undefined ? step.index
                : rows.findIndex(item => item.menu_id === step.menuId)
            const row = rows[selected]
            if (!row || row.kind !== "submenu" || !isSelectable(row))
                return {rows: [], title: "", available: false}
            previous = rows
            rows = row.children
            title = row.label
        }
        return {rows, title, previous, selected, available: true}
    }
    readonly property int depth: path.length
    readonly property bool nested: depth > (directRoot ? 1 : 0)
    readonly property bool showParent: nested && !cascade
    readonly property var previousRows: nested ? page.previous ?? [] : []
    readonly property int rowCount: page.rows.length
    readonly property bool indicatorColumn: page.rows.some(row => row.indicator === "radio" || row.indicator === "check")
    // Luma applications export stable hints alongside translated labels. They identify
    // artwork only. The original D-Bus action still determines activation.
    readonly property bool settingsMenu: bridge.menuInfo.window === source.window
        && bridge.menuInfo.app_id === "org.luma.Settings"
    readonly property bool filesMenu: bridge.menuInfo.window === source.window
        && bridge.menuInfo.app_id === "org.luma.Files"
    readonly property bool notesMenu: bridge.menuInfo.window === source.window
        && bridge.menuInfo.app_id === "org.luma.Probe"
    readonly property bool symbolColumn: filesMenu || ((notesMenu || settingsMenu) && !indicatorColumn)
    function commandSymbol(entry) {
        if (!symbolColumn || entry.kind !== "action") return ""
        if (notesMenu) {
            switch (entry.shortcut) {
            case "Ctrl+N": return "compose"
            case "Ctrl+Shift+N": return "new_window"
            case "Ctrl+O": return "folder"
            case "Ctrl+S": return "save"
            case "Ctrl+Shift+S": return "save_as"
            case "Ctrl+P": return "print"
            case "Ctrl+Z": return "undo"
            case "Ctrl+Shift+Z": return "redo"
            case "Ctrl+=": return "zoom_in"
            case "Ctrl+-": return "zoom_out"
            case "Ctrl+0": return "actual_size"
            case "Ctrl+A": return "select_all"
            case "Ctrl+H": return "search"
            case "F3": return "disclosure"
            case "Shift+F3": return "back"
            }
        }
        switch (entry.shortcut) {
        case "Ctrl+1": return "icon_view"
        case "Ctrl+2": return "list_view"
        case "Ctrl+3": return filesMenu ? "column_view" : ""
        case "Ctrl+4": return filesMenu ? "gallery_view" : ""
        case "Ctrl+H": return "show_hidden"
        case "Ctrl+Alt+S": return "sidebar"
        case "Ctrl+Alt+P": return "path_bar"
        case "Ctrl+/": return "status_bar"
        case "Ctrl+R": return "refresh"
        case "Ctrl+N": return "activate"
        case "Ctrl+T": return "new_tab"
        case "Ctrl+Shift+N": return "new_folder"
        case "Ctrl+O": return "open_with"
        case "Ctrl+Alt+O": return filesMenu ? "open_with" : ""
        case "Alt+Enter": return "info"
        case "Ctrl+Shift+T": return "reopen"
        case "Ctrl+W": return "close"
        case "Ctrl+X": return "cut"
        case "Ctrl+C": return "copy"
        case "Ctrl+V": return "clipboard"
        case "Ctrl+Alt+V": return filesMenu ? "move_here" : ""
        case "Ctrl+Shift+D": return "duplicate"
        case "Super+Backspace": return filesMenu ? "trash" : ""
        case "Enter / F2": return filesMenu ? "rename" : ""
        case "F2": return "rename"
        case "Ctrl+F": return "search"
        case "Alt+Left": return "back"
        case "Alt+Right": return "disclosure"
        case "Alt+Up": return "up"
        case "Ctrl+Shift+G": return filesMenu ? "folder" : ""
        case "Ctrl+L": return "folder"
        case "Ctrl+Shift+H": return "Home"
        case "Super+Shift+D": return filesMenu ? "OpenDesktop" : ""
        case "Ctrl+Shift+O": return "OpenDocuments"
        case "Ctrl+Alt+L": return "OpenDownloads"
        default:
            if (entry.label === qsTr("Desktop")) return "OpenDesktop"
            return entry.label === qsTr("Open Trash…") ? "trash" : ""
        }
    }
    readonly property int rowHeight: (settingsMenu || filesMenu || notesMenu) && !theme.highContrast ? 28 : 32
    readonly property int labelInset: symbolColumn || settingsMenu ? 4 : 0
    readonly property int selection: list.currentIndex
    popupType: Popup.Window
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    focus: true
    FontMetrics { id: metrics; font: menu.font }
    function columnSize(rows) {
        let preferred = 350
        if (settingsMenu || rows.length <= 9 || rows.some(row => row.divider_before)) {
            preferred = 248
            for (const row of rows) {
                const text = metrics.advanceWidth(row.label) + metrics.advanceWidth(row.shortcut || "")
                preferred = Math.max(preferred, Math.ceil(text) + 84 + labelInset)
            }
        }
        if (symbolColumn && rows.some(row => row.indicator)) preferred += 21
        return Math.max(1, Math.min(350, preferred, bridge.outputWidth - 24))
    }
    readonly property int singleWidth: columnSize(page.rows)
    readonly property int columnWidth: Math.max(singleWidth, nested ? columnSize(previousRows) : 0)
    readonly property int parentHeight: previousRows.length * rowHeight + 2 * padding
    readonly property int menuHeightBudget: Math.max(1, Math.min(settingsMenu ? bridge.outputHeight : 330,
        bottomLimit - parentPosition.y - theme.tokens.space.sm))
    readonly property int childHeight: rowCount * rowHeight + (showLoading ? 24 : 0) + 2 * padding
    // A long or narrow menu keeps the scrollable page and Back button.
    readonly property int cascadeBudget: {
        const dock = bridge.dockGeometry
        const bottom = bridge.dockPosition === "bottom" && dock.visible ? dock.y : bridge.outputHeight
        return Math.min(330, bottom - menu.barHeight - theme.tokens.space.sm)
    }
    readonly property bool cascade: nested && previousRows.length > 0
        && columnWidth * 2 + 24 <= bridge.outputWidth
        && Math.max(childHeight, parentHeight) <= cascadeBudget
    readonly property int childTop: cascade ? Math.max(0, Math.min(page.selected * rowHeight,
        menuHeightBudget - childHeight)) : 0
    readonly property int widthLimit: cascade ? 2 * columnWidth : singleWidth
    readonly property real heightLimit: Math.min(menuHeightBudget, cascade
        ? Math.max(parentHeight, childTop + childHeight) : childHeight + (showParent ? 38 : 0))
    leftPadding: padding + (cascade ? columnWidth : 0)
    topPadding: padding + childTop
    bottomPadding: padding + (cascade ? Math.max(0, heightLimit - childTop - childHeight) : 0)
    readonly property var columns: cascade ? {width: columnWidth, parentHeight: parentHeight,
        childTop: childTop, childHeight: childHeight} : null
    onColumnsChanged: if (opened) Qt.callLater(syncColumns)
    function syncColumns() {
        if (!opened) return
        if (columns) bridge.setPopupColumns(columns.width, columns.parentHeight, columns.childTop, columns.childHeight)
        else bridge.setPopupColumns(0, 0, 0)
    }
    readonly property var nativeMenuWindow: contentItem.Window.window
    width: widthLimit
    height: heightLimit
    padding: theme.tokens.space.sm
    property int layoutRevision: 0
    Component.onCompleted: bridge.registerPopup(menu)
    // A wider output can leave the application header and its popup fixed.
    // Revoke held actions even when none of the popup bounds changed.
    readonly property int outputWidth: bridge.outputWidth
    onOutputWidthChanged: {
        layoutRevision += 1
        if (directRoot && visible) close()
    }
    onParentPositionChanged: layoutChanged()
    onWidthLimitChanged: layoutChanged()
    onHeightLimitChanged: layoutChanged()
    onHeightChanged: Qt.callLater(reposition)
    Connections {
        target: menu.nativeMenuWindow
        function onWidthChanged() { Qt.callLater(menu.reposition) }
        function onHeightChanged() { Qt.callLater(menu.reposition) }
    }
    Timer {
        id: labelPrefixTimeout
        interval: 850
        onTriggered: menu.labelPrefix = ""
    }

    function layoutChanged() {
        layoutRevision += 1
        Qt.callLater(reposition)
    }
    function fitFrame() {
        // The Wayland window can finish resizing before Qt updates the popup frame.
        if (!opened || nativeMenuWindow?.height !== heightLimit) return
        const frame = contentItem.parent
        if (frame && frame === background.parent) {
            if (frame.height !== heightLimit) frame.height = heightLimit
            if (nativeMenuWindow.width === widthLimit && frame.width !== widthLimit) frame.width = widthLimit
        }
    }
    function reposition() {
        if (!opened) return
        bridge.repositionPopup(menu, widthLimit, heightLimit)
        fitFrame()
    }
    function revealSelection() {
        if (opened && list.currentIndex >= 0) list.positionViewAtIndex(list.currentIndex, ListView.Contain)
    }
    property var directRoot: null
    signal stepHeader(int direction)
    function followHeader(root) {
        if (!directRoot || !opened || awaitingFocus || !bridge.windowMenuFocused(menu)
                || originalWindow !== root.window || root.index === directRoot.index) return
        // Disarm the previous branch before replacing its delegates.
        branchDelay.stop()
        parentDelay.stop()
        list.currentItem?.cancel()
        clearLabelPrefix()
        if (previewRoot && preparing) {
            // The exporter handles AboutToShow serially. Keep only the latest
            // destination while one request is already in flight.
            directRoot = root
            return
        }
        pending = null
        directRoot = root
        path = []
        enterRoot()
    }
    function enterRoot() {
        if (!directRoot) { focusFirst(); return }
        const index = directRoot.menuId === undefined ? directRoot.index
            : source.entries.findIndex(row => row.menu_id === directRoot.menuId)
        const row = source.entries[index]
        if (directRoot.window !== source.window || row?.kind !== "submenu"
                || row.label !== directRoot.label || !isSelectable(row)) {
            close()
            return
        }
        if (row.menu_id === undefined) visit(index, undefined)
        else beginPreparation(index, row.menu_id)
    }
    function openPair(press, release, root = null) {
        directRoot = root
        if (bridge.beginPopupInput(menu, 0, press, release)) open()
    }
    function openKey(root = null) {
        directRoot = root
        if (bridge.beginPopupInput(menu, 1, bridge.capturePopupInput(), "")) {
            // The first hover can still carry coordinates from another Shell surface.
            // Keep the root selection until native entry or motion, as on Left.
            if (!root) keyboardReturn = true
            open()
        }
    }
    function openAccessible(root = null) {
        directRoot = root
        if (bridge.beginPopupAccessible(menu)) open()
    }
    function isSelectable(row) {
        return (row.kind === "submenu" && row.enabled !== false)
            || (row.kind === "action" && row.enabled === true)
    }
    function selectableRow(start, direction) {
        for (let index = start; index >= 0 && index < rowCount; index += direction) {
            if (isSelectable(page.rows[index])) return index
        }
        return -1
    }
    function clearLabelPrefix() {
        labelPrefix = ""
        labelPrefixTimeout.stop()
    }
    function findLabelPrefix(prefix, includeCurrent) {
        const start = Math.max(0, list.currentIndex + (includeCurrent ? 0 : 1))
        for (let offset = 0; offset < rowCount; offset++) {
            const index = (start + offset) % rowCount
            const row = page.rows[index]
            if (isSelectable(row) && row.label.toLowerCase().startsWith(prefix)) return index
        }
        return -1
    }
    function jumpToLabel(event) {
        if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return false
        if (/[\x00-\x1f\x7f-\x9f]/.test(event.text)) return false
        if (!event.text.trim() && !(event.key === Qt.Key_Space && labelPrefix)) return false
        if (event.isAutoRepeat) return true
        list.currentItem?.cancel()
        const key = event.text.toLowerCase()
        let prefix = labelPrefix + key
        let index = findLabelPrefix(prefix, labelPrefix !== "")
        if (index < 0 && labelPrefix === key) {
            prefix = key
            index = findLabelPrefix(prefix, false)
        }
        if (index >= 0) {
            labelPrefix = prefix
            if (index !== list.currentIndex) focusRow(index)
        }
        if (labelPrefix) labelPrefixTimeout.restart()
        return true
    }
    function focusRow(index) {
        branchDelay.stop()
        if (!visible) return
        list.currentIndex = index
        if (index >= 0) list.positionViewAtIndex(index, ListView.Contain)
        list.forceActiveFocus()
    }
    function focusFirst() { focusRow(selectableRow(0, 1)) }
    function moveSelection(start, direction) {
        clearLabelPrefix()
        list.currentItem?.cancel()
        const index = selectableRow(start, direction)
        if (index >= 0) focusRow(index)
    }
    function movePage(direction) {
        clearLabelPrefix()
        list.currentItem?.cancel()
        const rowsPerPage = Math.max(1, Math.floor(list.height / rowHeight))
        const current = list.currentIndex
        const start = current < 0 ? (direction > 0 ? 0 : rowCount - 1)
            : Math.max(0, Math.min(rowCount - 1, current + rowsPerPage * direction))
        let index = selectableRow(start, direction)
        if (index < 0) index = selectableRow(start, -direction)
        if (index >= 0 && index !== current) focusRow(index)
    }
    function restoreSelection(opening) {
        if (!visible || opening !== bridge.windowMenuOpening(menu)) return
        if (!page.available) {
            close()
            return
        }
        if (!list.activeFocus || preparing || !bridge.windowMenuFocused(menu)) return
        const current = list.currentIndex
        const next = selectableRow(Math.max(0, current), 1)
        if (next !== current)
            focusRow(next >= 0 ? next : selectableRow(current - 1, -1))
    }
    function beginPreparation(index, menuId) {
        const opening = bridge.windowMenuOpening(menu)
        if (!opening.length) return
        const token = source.prepare(originalWindow, menuId)
        if (token.length) {
            pending = {token: token, opening: opening, index: index, menuId: menuId}
            // The disabled preview must not accept commands. Its parent can
            // still navigate the bar while the exporter prepares the rows.
            if (previewRoot) contentItem.forceActiveFocus()
        }
    }
    function visit(index, menuId) {
        path = [...path, {index: index, menuId: menuId}]
        Qt.callLater(focusFirst)
    }
    function openSubmenu(index) {
        const menuId = page.rows[index]?.menu_id
        if (menuId === undefined) visit(index, menuId)
        else beginPreparation(index, menuId)
    }
    function back() {
        if (directRoot && depth <= 1) { close(); return }
        if (preparing) {
            pending = null
            return
        }
        if (!depth) return
        const child = path[path.length - 1]
        path = path.slice(0, -1)
        Qt.callLater(focusRow, child.index)
    }
    onAboutToShow: {
        previewReleases = 0
        originalWindow = source.window
        originalTopology = source.topology
        path = []
        pending = null
    }
    // A fast AboutToShow reply can arrive before Wayland grants focus.
    // Start once, when this opening can actually accept its response.
    property bool awaitingFocus: false
    Connections {
        target: menu.bridge
        function onPopupPointerMoved(popup, x, y, held) {
            if (popup !== menu || held || menu.preparing || !menu.opened) return
            menu.keyboardReturn = false
            if (!menu.cascade) return
            parentDelay.stop()
            const pos = parentRows.mapFromGlobal(x, y)
            const index = parentRows.indexAt(pos.x, pos.y)
            if (index < 0 || index === menu.page.selected || !menu.isSelectable(menu.previousRows[index])) return
            // Crossing the parent on the way out must not resize a popup
            // while another surface is receiving a click.
            if (list.currentItem?.activationKey) {
                list.currentItem.cancel()
                return
            }
            parentDelay.index = index
            parentDelay.start()
        }
        function onNativeFocusChanged() { Qt.callLater(menu.prepareOpening) }
    }
    onOpened: {
        Qt.callLater(reposition)
        awaitingFocus = true
        prepareOpening()
    }
    function prepareOpening() {
        if (!awaitingFocus || !opened || !bridge.windowMenuFocused(menu)) return
        awaitingFocus = false
        beginPreparation(-1, 0)
        if (!preparing || !directRoot) enterRoot()
    }
    Timer {
        id: branchDelay
        interval: 180
        property int index: -1
        onTriggered: {
            const entry = menu.page.rows[index]
            if (menu.opened && !menu.preparing && list.currentIndex === index && listPointer.hovered
                    && entry?.kind === "submenu" && menu.isSelectable(entry) && !list.currentItem?.down)
                menu.openSubmenu(index)
        }
    }
    Timer {
        id: parentDelay
        interval: 100
        property int index: -1
        onTriggered: {
            if (!menu.opened || !menu.cascade || menu.preparing || !parentHover.hovered) return
            menu.back()
            Qt.callLater(menu.focusRow, index)
        }
    }
    onPathChanged: {
        parentDelay.stop()
        branchDelay.stop()
        listPointer.lastPosition = Qt.point(-1,-1)
        clearLabelPrefix()
    }
    onClosed: {
        keyboardReturn = false
        branchDelay.stop()
        source.dismiss(originalWindow)
        awaitingFocus = false
        pending = null
        clearLabelPrefix()
    }
    onPreparingChanged: if (!preparing) showLoading = false
    Connections {
        target: menu.source
        function onPreparationSlow(token) {
            if (menu.visible && menu.pending?.token === token) menu.showLoading = true
        }
        function onChanged() {
            if (!menu.visible) return
            if (menu.originalWindow !== menu.source.window || !menu.source.entries.length) {
                menu.close()
                return
            }
            const reply = menu.source.preparation
            const requested = menu.pending
            if (requested && reply.token === requested.token) {
                menu.pending = null
                if (reply.accepted && requested.menuId === reply.menu_id
                        && requested.opening === menu.bridge.windowMenuOpening(menu)
                        && menu.bridge.windowMenuFocused(menu)) {
                    menu.originalTopology = menu.source.topology
                    if (requested.index < 0 || (menu.previewRoot && menu.directRoot.menuId !== requested.menuId))
                        menu.enterRoot()
                    else menu.visit(requested.index, requested.menuId)
                    return
                }
            }
            // A reply to a dismissed submenu may refresh a branch that the
            // current popup is not displaying. Its reply cannot navigate here.
            if (reply.accepted && reply.menu_id > 0 && !menu.path.some(step => step.menuId === reply.menu_id))
                menu.originalTopology = menu.source.topology
            if (menu.originalTopology !== menu.source.topology) menu.close()
            else Qt.callLater(menu.restoreSelection, menu.bridge.windowMenuOpening(menu))
        }
    }
    component MenuRow: ItemDelegate {
        id: row
        required property int index
        required property var entry
        property bool indicators: menu.indicatorColumn
        readonly property bool submenu: entry.kind === "submenu"
        readonly property bool heading: entry.kind === "heading"
        readonly property bool radio: entry.indicator === "radio"
        readonly property bool hasIndicator: radio || entry.indicator === "check"
        readonly property string shortcut: entry.shortcut ?? ""
        width: ListView.view.width
        height: menu.rowHeight
        Rectangle {
            visible: row.entry.divider_before === true
            x: 7
            width: parent.width - 14
            height: 1
            color: theme.highContrast ? theme.tokens.colors.border : Qt.alpha(theme.tokens.colors.text, 0.18)
            Accessible.ignored: true
        }
        text: entry.label ?? ""
        enabled: menu.isSelectable(entry)
        checked: entry.checked === true
        highlighted: ListView.isCurrentItem && enabled
        property color ink: highlighted ? theme.tokens.colors.onAccent
            : enabled ? theme.tokens.colors.text : theme.tokens.menuInk.disabled
        // Inset the painted selection only. The entire row still
        // accepts pointer input, including the gap at a divider.
        topInset: 2
        bottomInset: 2
        background: Rectangle {
            radius: theme.highContrast ? theme.tokens.radius.small : theme.tokens.radius.panel - menu.padding
            color: !row.highlighted ? "transparent" : row.down
                ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent
            Rectangle {
                anchors.fill: parent
                anchors.margins: 1
                radius: Math.max(0, parent.radius - 1)
                visible: theme.highContrast && row.highlighted && row.enabled && list.activeFocus
                color: "transparent"
                border.width: 2
                border.color: theme.tokens.colors.focusContrast
                Accessible.ignored: true
            }
        }
        Accessible.name: submenu ? qsTr("%1, submenu").arg(text) : text
        Accessible.description: shortcut ? qsTr("Shortcut: %1").arg(shortcut) : ""
        Accessible.role: {
            if (heading) return Accessible.Heading
            if (radio) return Accessible.RadioButton
            return hasIndicator ? Accessible.CheckBox : Accessible.MenuItem
        }
        Accessible.focusable: !heading
        Accessible.checkable: hasIndicator
        contentItem: RowLayout {
            Loader {
                visible: row.indicators
                Layout.preferredWidth: 16
                Layout.preferredHeight: 18
                id: indicatorGlyph
                readonly property bool search: menu.settingsMenu && row.shortcut === "Ctrl+F"
                active: visible && ((row.hasIndicator && row.checked) || search)
                sourceComponent: Item {
                    PanelSymbol {
                        anchors.centerIn: parent
                        glyph: indicatorGlyph.search ? "search"
                            : row.radio ? "menu_radio" : "menu_check"
                        ink: row.ink
                    }
                }
            }
            Loader {
                id: commandGlyph
                Layout.preferredWidth: 16
                Layout.preferredHeight: 18
                readonly property string symbol: menu.commandSymbol(row.entry)
                active: symbol.length > 0
                visible: menu.symbolColumn
                sourceComponent: symbol === "Home" || symbol.startsWith("Open") ? locationIcon : panelIcon
                Component {
                    id: locationIcon
                    Item {
                        SystemMenuSymbol {
                            anchors.centerIn: parent
                            action: commandGlyph.symbol
                            ink: row.ink
                        }
                    }
                }
                Component {
                    id: panelIcon
                    Item {
                        PanelSymbol {
                            anchors.centerIn: parent
                            glyph: commandGlyph.symbol
                            ink: row.ink
                        }
                    }
                }
            }
            Label {
                color: row.ink
                Layout.leftMargin: menu.labelInset
                Layout.fillWidth: true
                text: row.text
                textFormat: Text.PlainText
                elide: Text.ElideRight
                font.bold: row.heading
                Accessible.ignored: true
            }
            MenuShortcutLabel {
                alignKey: true
                color: row.highlighted || !row.enabled ? row.ink : theme.tokens.menuInk.muted
                visible: row.shortcut.length > 0
                Layout.maximumWidth: row.width * 0.45
                shortcut: row.shortcut
                elide: Text.ElideRight
            }
            Luma.SubmenuChevron {
                ink: row.ink
                visible: row.submenu
            }
        }
    }
    // The wallpaper under translucent rows varies by screen position.
    // Keep the reflected rim but give long remote lists a stable surface
    // so the exporter can verify and copy the previous glyph pixels.
    readonly property bool stableRows: bridge.headlessPreview && list.contentHeight > list.height
    background: Item {
        PopupBackdrop {
            reflectedEdge: true
            solidCenter: !menu.cascade && menu.stableRows
            appearance: theme
            width: menu.cascade ? menu.columnWidth : parent.width
            height: menu.cascade ? menu.parentHeight : parent.height
            ListView {
                id: parentRows
                HoverHandler { id: parentHover; blocking: false }
                visible: menu.cascade
                anchors.fill: parent
                anchors.margins: menu.padding
                interactive: false
                model: menu.cascade ? menu.previousRows.length : 0
                currentIndex: menu.cascade ? menu.page.selected : -1
                delegate: MenuRow {
                    entry: menu.previousRows[index] ?? {}
                    indicators: menu.previousRows.some(item => item.indicator)
                    focusPolicy: Qt.NoFocus
                    Accessible.ignored: true
                    // The ancestor is a visual path. Keep the command and the
                    // pointer grab on the active list, including during Dock clicks.
                    enabled: false
                    highlighted: index === menu.page.selected
                    ink: highlighted ? theme.tokens.colors.onAccent
                        : menu.isSelectable(entry) ? theme.tokens.colors.text : theme.tokens.menuInk.disabled
                }
            }
        }
        PopupBackdrop {
            reflectedEdge: true
            solidCenter: menu.stableRows
            visible: menu.cascade
            appearance: theme
            x: menu.columnWidth
            y: menu.childTop
            width: menu.columnWidth
            height: menu.childHeight
        }
    }
    contentItem: ColumnLayout {
        // Keep activation keys inside the disabled preview. Arrow navigation
        // still works while the application prepares the selected menu.
        function previewActivation(key) {
            return menu.previewRoot && menu.preparing
                && (key === Qt.Key_Return || key === Qt.Key_Enter || key === Qt.Key_Space)
        }
        Keys.onPressed: event => {
            if (previewActivation(event.key)) {
                event.accepted = true
                return
            }
            if (!menu.previewRoot || !menu.preparing || (event.key !== Qt.Key_Left && event.key !== Qt.Key_Right))
                return
            event.accepted = true
            if (!event.isAutoRepeat) menu.stepHeader(event.key === Qt.Key_Left ? -1 : 1)
        }
        Keys.onReleased: event => {
            if (!previewActivation(event.key)) return
            event.accepted = true
            if (!event.isAutoRepeat) ++menu.previewReleases
        }
        spacing: theme.tokens.space.xs
        Item {
            id: parentHeader
            visible: menu.showParent
            Layout.preferredHeight: 32
            Layout.fillWidth: true
            Rectangle {
                anchors.bottom: parent.bottom
                anchors.horizontalCenter: parent.horizontalCenter
                width: parent.width - 14
                height: 1
                color: theme.highContrast ? theme.tokens.colors.border : Qt.alpha(theme.tokens.colors.text, 0.18)
            }
            ToolButton {
                id: parentButton
                width: 27
                height: 30
                padding: 0
                hoverEnabled: true
                contentItem: Item {
                    PanelSymbol {
                        anchors.centerIn: parent
                        glyph: "back"
                        ink: theme.tokens.colors.text
                    }
                }
                background: Rectangle {
                    radius: theme.tokens.radius.small
                    color: parentButton.down ? theme.tokens.colors.selection
                        : parentButton.hovered ? theme.tokens.colors.panel : "transparent"
                    border.width: parentButton.visualFocus ? 2 : 0
                    border.color: theme.tokens.colors.focus
                }
                Accessible.name: qsTr("Back to parent menu")
                HoverHandler { id: backPointer; blocking: false }
                onClicked: {
                    const parked = backPointer.hovered ? backPointer.point.scenePosition : null
                    menu.back()
                    // The first parent row can appear under the removed button.
                    // Keep the originating submenu selected until actual motion.
                    if (parked) listPointer.lastPosition = parked
                }
            }
            Label {
                anchors.left: parentButton.right
                anchors.right: parent.right
                anchors.verticalCenter: parentButton.verticalCenter
                text: menu.page.title
                textFormat: Text.PlainText
                elide: Text.ElideRight
                font.bold: true
                Accessible.role: Accessible.Heading
            }
        }
        ListView {
            id: list
            enabled: !menu.previewRoot
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            onHeightChanged: Qt.callLater(menu.revealSelection)
            // Keep the hovered command under the pointer during wheel animation.
            // Keyboard navigation and explicit positioning also change contentY.
            onContentYChanged: if (moving && listPointer.hovered) listPointer.followPointer(true)
            onMovementEnded: if (listPointer.hovered) listPointer.followPointer(true)
            // Pixel deltas already carry the intended displacement. A MouseArea
            // can pass ordinary notches back to the list's animated wheel path.
            MouseArea {
                anchors.fill: parent
                enabled: list.contentHeight > list.height
                acceptedButtons: Qt.NoButton
                z: 2
                onWheel: event => {
                    const delta = event.pixelDelta
                    if (Math.abs(delta.y) <= Math.abs(delta.x) || event.modifiers !== Qt.NoModifier
                            || event.buttons !== Qt.NoButton) {
                        event.accepted = false
                        return
                    }
                    list.cancelFlick()
                    const bottom = list.originY + list.contentHeight - list.height
                    list.contentY = Math.max(list.originY, Math.min(bottom, list.contentY - delta.y))
                    if (listPointer.hovered) listPointer.followPointer(true)
                    event.accepted = true
                }
            }
            // Each page has distinct accessible rows. Action state updates
            // preserve the page's delegates and keyboard focus.
            model: {
                const pagePath = menu.path.map(step => step.menuId ?? step.index).join("/")
                return Array.from({length: menu.rowCount}, (_, index) => pagePath + ":" + index)
            }
            // Track motion even within one row so a parked pointer never
            // competes with arrow keys, and a small movement takes over again.
            HoverHandler {
                id: listPointer
                property point lastPosition: Qt.point(0, 0)
                function rowAtPointer() {
                    const pos = point.scenePosition
                    const local = list.contentItem.mapFromItem(null, pos.x, pos.y)
                    return list.indexAt(local.x, local.y)
                }
                function followPointer(afterScroll = false) {
                    // The content item moves under a parked pointer. Compare
                    // scene positions and map into the scrolled list only once.
                    const pos = point.scenePosition
                    if (!afterScroll && pos.x === lastPosition.x && pos.y === lastPosition.y) return
                    lastPosition = pos
                    if (!menu.opened || menu.preparing || !list.enabled
                            || point.pressedButtons !== Qt.NoButton || (list.moving && !afterScroll)) return
                    const index = rowAtPointer()
                    if (branchDelay.index !== index) branchDelay.stop()
                    if (index < 0 || index >= menu.rowCount) return
                    if (!menu.isSelectable(menu.page.rows[index])) {
                        // A parked pointer over a heading or disabled action
                        // must not leave the previous command armed for Return.
                        menu.clearLabelPrefix()
                        if (list.currentItem) {
                            list.currentItem.cancel()
                            list.currentItem.focus = false
                        }
                        list.currentIndex = -1
                        list.forceActiveFocus()
                        return
                    }
                    if (!list.moving && menu.page.rows[index].kind === "submenu" && !branchDelay.running
                            && 2 * Math.max(menu.singleWidth, menu.columnSize(menu.page.rows[index].children ?? []))
                                + 24 <= menu.bridge.outputWidth
                            && Math.max(menu.rowCount, menu.page.rows[index].children?.length ?? 0)
                                * menu.rowHeight + 2 * menu.padding <= menu.cascadeBudget) {
                        branchDelay.index = index
                        branchDelay.start()
                    }
                    if (index === list.currentIndex) return
                    menu.clearLabelPrefix()
                    list.currentItem?.cancel()
                    list.currentIndex = index
                }
                onHoveredChanged: if (!hovered) {
                    lastPosition = Qt.point(0, 0)
                    branchDelay.stop()
                }
                // Rebuilding the parent page can synthesize a hover from a
                // different Shell surface. Only native entry or motion in this
                // popup takes selection back from Left. Wheel scrolling still
                // rechecks the row under a stationary pointer directly.
                onPointChanged: if (hovered && !menu.keyboardReturn) followPointer()
            }
            keyNavigationEnabled: false
            Accessible.name: menu.depth ? menu.page.title : qsTr("Application actions")
            Accessible.role: Accessible.List
            Keys.onLeftPressed: event => {
                if (event.isAutoRepeat) return
                if (menu.directRoot && menu.depth === 1 && !menu.preparing) menu.stepHeader(-1)
                else if (menu.depth || menu.preparing) {
                    if (!menu.preparing) menu.keyboardReturn = true
                    menu.back()
                }
            }
            Keys.onRightPressed: event => {
                if (menu.directRoot && menu.depth === 1 && !menu.preparing && !currentItem?.submenu) {
                    if (!event.isAutoRepeat) menu.stepHeader(1)
                } else event.accepted = false
            }
            function stepRow(direction) {
                const anchor = currentIndex < 0 && listPointer.hovered
                    ? listPointer.rowAtPointer() : currentIndex
                menu.moveSelection(anchor < 0 && direction < 0 ? count - 1 : anchor + direction, direction)
            }
            Keys.onUpPressed: stepRow(-1)
            Keys.onDownPressed: stepRow(1)
            Keys.onPressed: function(event) {
                if (event.key === Qt.Key_Home) menu.moveSelection(0, 1)
                else if (event.key === Qt.Key_End) menu.moveSelection(count - 1, -1)
                else if (event.key === Qt.Key_PageUp) menu.movePage(-1)
                else if (event.key === Qt.Key_PageDown) menu.movePage(1)
                else if (!menu.jumpToLabel(event)) return
                event.accepted = true
            }
            delegate: MenuRow {
                entry: menu.page.rows[index] ?? {}
                property string opening: ""
                property string revision: ""
                property int layoutRevision: 0
                property int activationKey: 0
                function cancel() {
                    opening = ""
                    activationKey = 0
                }
                function arm() {
                    branchDelay.stop()
                    opening = !menu.preparing && menu.bridge.captureInput() ? menu.bridge.windowMenuOpening(menu) : ""
                    revision = menu.source.generation
                    layoutRevision = menu.layoutRevision
                }
                function submit() {
                    if (!enabled || menu.previewRoot || menu.preparing || !menu.bridge.windowMenuFocused(menu)) return
                    if (submenu) menu.openSubmenu(index)
                    else if (menu.source.activate(menu.originalWindow, menu.source.generation, entry.action))
                        menu.close()
                }
                function finish() {
                    const original = opening
                    cancel()
                    if (original.length && original === menu.bridge.windowMenuOpening(menu)
                            && revision === menu.source.generation && layoutRevision === menu.layoutRevision)
                        submit()
                }
                onPressed: arm()
                onCanceled: cancel()
                onClicked: finish()
                onEntryChanged: cancel()
                onActiveFocusChanged: if (!activeFocus) cancel()
                Keys.onPressed: function(event) {
                    if (event.key === Qt.Key_Space && menu.jumpToLabel(event)) {
                        event.accepted = true
                        return
                    }
                    if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter && event.key !== Qt.Key_Right)
                        return
                    if (event.key === Qt.Key_Right && !submenu) return
                    event.accepted = true
                    if (!event.isAutoRepeat) {
                        arm()
                        activationKey = event.key
                    }
                }
                Keys.onReleased: function(event) {
                    if (activationKey === event.key && !event.isAutoRepeat) {
                        event.accepted = true
                        finish()
                    }
                }
                Accessible.onPressAction: submit()
            }
            ScrollBar.vertical: ScrollBar { visible: size < 1 }
        }
        // Keep the first command anchored when the delayed notice appears.
        RowLayout {
            visible: menu.showLoading
            Layout.fillWidth: true
            Layout.preferredHeight: 20
            Layout.leftMargin: theme.tokens.space.md
            Layout.rightMargin: theme.tokens.space.md
            spacing: theme.tokens.space.sm
            Item {
                Layout.preferredWidth: 16
                Layout.preferredHeight: 16
                Accessible.ignored: true
                Repeater {
                    model: menu.showLoading ? 8 : 0
                    delegate: Item {
                        required property int index
                        anchors.fill: parent
                        rotation: 45 * index
                        Rectangle {
                            anchors.horizontalCenter: parent.horizontalCenter
                            width: 2
                            height: 5
                            radius: 1
                            color: theme.tokens.colors.text
                            opacity: theme.reduceMotion ? 0.7 : (index + 2) / 9
                        }
                    }
                }
                RotationAnimator on rotation {
                    running: menu.showLoading && menu.opened && !theme.reduceMotion
                    from: 0
                    to: 360
                    duration: 900
                    loops: Animation.Infinite
                }
            }
            Label {
                Layout.fillWidth: true
                text: qsTr("Loading menu…")
                color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.menuInk.muted
                font.pixelSize: theme.tokens.font.small
                elide: Text.ElideRight
                Accessible.name: text
                Accessible.role: Accessible.Notification
                Accessible.focusable: false
            }
        }
    }
}
