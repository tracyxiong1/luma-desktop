import Qt.labs.platform as Platform
import QtQuick
import QtQuick.Window
import QtQuick.Shapes as Shapes
import QtQuick.Controls
import QtQuick.Layouts
import QtQml.Models
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root

    FileDate {
        id: fileDate
        running: root.visible && !listing.iconView && root.width >= 760
    }

    // Keep selection visible behind another window without advertising keyboard focus.
    readonly property bool subdued: !chrome.decoratedActive && !theme.highContrast
    readonly property color sidebarSelection: chrome.sidebarHighlight(theme.tokens.colors.selection)
    readonly property color currentLocationText: theme.highContrast ? theme.tokens.colors.text
        : chrome.focusColor(theme.tokens.colors.text, theme.tokens.colors.accentPressed)
    readonly property color sidebarIcon: theme.highContrast ? theme.tokens.colors.accent
        : chrome.focusColor(theme.tokens.colors.muted, theme.tokens.colors.accent)
    readonly property color passiveSelection: !subdued ? theme.tokens.colors.selection
        : theme.scheme === "dark" ? "#48484d" : "#dcdce0"

    component FavoriteButton: ToolButton {
        id: favoriteControl
        hoverEnabled: true
        implicitWidth: 28
        implicitHeight: 28
        background: Rectangle {
            radius: height / 2
            color: favoriteControl.down ? theme.tokens.colors.selection
                : favoriteControl.hovered ? theme.tokens.colors.panel : "transparent"
            border.width: favoriteControl.visualFocus ? 2 : 0
            border.color: theme.tokens.colors.focus
        }
        Luma.WindowHint {
            appearance: theme
            visible: !goPanel.visible && favoriteControl.hovered && !favoriteControl.down
            text: visible || favoriteControl.hovered ? favoriteControl.Accessible.name : ""
        }
    }
    component SidebarPathHint: Luma.WindowHint {
        required property ItemDelegate row
        required property ListView list
        required property bool receivingDrag
        appearance: theme
        visible: !goPanel.visible && row.hovered && !row.down && row.visible && !list.moving
            && !receivingDrag && !listing.Drag.active && !tabs.Drag.active
            && !favoriteList.dragKey && !favoriteOrderMenu.visible
        text: row.Accessible.description
    }
    palette: Luma.ControlPalette { appearance: theme }
    visible: false
    width: 940
    height: 620
    minimumWidth: 320
    minimumHeight: 88
    title: {
        const tab = browser.tabs[browser.activeTab]
        if (!tab) return qsTr("Files")
        return tab.home ? qsTr("%1 — Files", "home folder").replace("%1", () => tab.title)
                        : tab.title + " — " + qsTr("Files")
    }
    color: "transparent"
    readonly property bool compactHeight: height < 400
    readonly property bool shortBrowser: height < 262
    readonly property bool compactWidth: width < (fileWindows.iconView ? 620 : 540) || shortBrowser
    property bool startInTrash: false
    property bool reviewEmptyTrashOnOpen: false
    readonly property bool showingTrash: trashBrowser.visible
    onShowingTrashChanged: fileWindows.setTrashVisible(browser, showingTrash)
    property QtObject popupForAddress: null
    property bool nameFilterOpen: browser.nameFilter.length > 0
    readonly property string browsingStatus: browser.addressPending ? qsTr("Finding path…")
        : browser.busy ? qsTr("Loading…") : browser.status
    readonly property bool taskDialogOpen: operationDialog.visible || conflictDialog.visible || closeTask.visible
        || historyDialog.visible || recoveryDialog.visible || queueDialog.visible || batchDetailsDialog.visible
        || batchRenameDialog.visible || trashBrowser.visible
    readonly property bool chromeBlocked: goPanel.visible || taskDialogOpen || propertiesDialog.visible || fileMenu.visible
        || tabMenu.visible || navigationHistory.visible
    readonly property bool canChangeView: active && !chromeBlocked && !root.previewVisible
        && !listing.Drag.active && !fileDrop.containsDrag && !tabs.Drag.active && !marquee.armed
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        id: chrome
        // Give the unified controls 10px above and below their 32px surfaces.
        controlBandHeight: unified && !root.compactHeight ? 52 : 44
        // Keep the close disc above the Home icon when navigation wraps.
        minimumControlCenter: 22 + (sidebar.parent === sidebarSlot && !collapsed ? sidebarFrameWidth : 0)
        blendIntoContent: headerTabs
        // Keep the drag area close to the list background while the sidebar carries the wallpaper tint.
        contentTintAtTop: splitMaterial ? 0.72 : 0
        // Only the last toolbar row meets the column headings.
        readonly property bool meetsColumns: listing.detailedColumns && !root.nameFilterOpen
            && !theme.highContrast && viewTools.inlineTools
        ColumnFade {
            visible: chrome.packed && chrome.meetsColumns
            anchors.leftMargin: chrome.sidebarSize.width
        }
        // Paint beneath the reparented controls without adding input targets.
        readonly property bool splitNavigation: unified && root.width >= 940
        // Keep the grouped controls clear of the green button and sidebar rim.
        readonly property int historyWidth: splitNavigation ? 28 : 26
        HeaderGroup {
            visible: chrome.splitNavigation && !theme.highContrast
            x: sidebarButton.x - 2
            width: sidebarButton.width + 4
        }
        HeaderGroup {
            x: (chrome.splitNavigation ? historyPair.x : sidebarButton.x) - 2
            width: historyPair.x + historyPair.width + 2 - x
        }
        HeaderGroup {
            visible: chrome.headerTabs && !chrome.packed && !theme.highContrast
            x: tabToolbar.x + (restoreSlot.visible ? restoreSlot.x : tabPicker.visible ? tabPicker.x : newTab.x) - 3
            readonly property Item lastCommand: windowButton.visible ? windowButton : closeTab
            width: tabToolbar.x + lastCommand.x + lastCommand.width + 3 - x
        }
        HeaderGroup {
            visible: taskToolbar.inlineActions && !theme.highContrast
            x: tabToolbar.x + (chrome.packed && restoreSlot.visible ? restoreSlot.x : inlineTaskSlot.x) - 3
            width: tabToolbar.x + inlineTaskSlot.x
                + fileActionsSlot.x + fileActionsSlot.width + 3 - x
        }
        HeaderGroup {
            visible: taskToolbar.inlineActions && !theme.highContrast
            x: tabToolbar.x + inlineTaskSlot.x + (undoTask.visible ? undoTask.x : queueButton.x) - 3
            width: tabToolbar.x + inlineTaskSlot.x + (chrome.separateFilter
                ? taskHistory.x + taskHistory.width : inlineTaskSlot.width) + 3 - x
        }
        HeaderGroup {
            visible: chrome.separateFilter && !theme.highContrast
            // Match the standalone sidebar disc without shrinking the hit target.
            x: tabToolbar.x + inlineTaskSlot.x + trailingFilter.x + (trailingFilter.width - width) / 2
            width: height
        }
        sidebarSize: unified && sidebar.parent === sidebarSlot
            ? Qt.size(sidebarSlot.width, sidebar.height) : Qt.size(0, 0)
        readonly property bool unified: root.width >= 760 && !root.shortBrowser
        // The action groups fit before there is room for inline navigation.
        readonly property bool mediumHeader: headerTabs && root.width >= 640 && !unified
        readonly property bool denseHeader: (mediumHeader && root.width < 720)
            || (tabbedNavigation && root.width < 820)
        // Reserve the traffic lights, at least 144px of tabs, a 96px drag target
        // and the full group of tab commands before lifting the strip.
        readonly property bool headerTabs: !root.shortBrowser && root.width >= 560
        // The controls keep their positions when the sidebar gives the list its width.
        readonly property int leadingWidth: 170
        property bool sidebarHidden: false
        readonly property bool collapsed: unified && sidebarHidden
        // Leave room for the icon-size picker and reopening a closed tab together.
        readonly property bool single: unified && root.width >= 880 && browser.tabs.length === 1
        property bool pathOpen: false
        readonly property bool packed: single && !pathOpen
        readonly property bool tabbedNavigation: unified && !single
        readonly property bool toggleAddress: unified || mediumHeader
        readonly property bool navigationOnly: (mediumHeader || tabbedNavigation) && !pathOpen
        // Keep the task group anchored while the size picker appears.
        // Grouping history in the sidebar frees 62px before the 940px split.
        // Reserve the same 96px drag region and command sizes at both thresholds.
        // Pool the three 2px gaps in the icon-view group for the Search separator.
        // Opening the address editor must not move the trailing actions or Search.
        readonly property int extraWidth: single ? root.width - (splitNavigation ? 940 : 880)
            + (browser.hasClosedTabs ? 0 : 30) + 6 : 0
        readonly property int taskCount: browser.hasClosedTabs ? 7 : 6
        readonly property int taskWidth: 28 + Math.min(4, Math.floor(extraWidth / taskCount))
        // Keep the right gap fixed too, so the view switch stays under the pointer.
        readonly property int spareWidth: extraWidth - taskCount * (taskWidth - 28)
        readonly property bool separateFilter: single && spareWidth >= 12
        // Mirror the close control's inset with the standalone Search disc.
        // Borrow from the inter-group gap before shrinking any click targets.
        readonly property int searchInset: separateFilter ? Math.max(0, controlBandHeight / 2 - taskWidth / 2 - 8) : 0
        readonly property int groupSpace: spareWidth - searchInset - (separateFilter ? 8 : 0)
        readonly property int taskGap: Math.min(4, groupSpace)
        // List view releases the 28px size picker and has one fewer expanding control.
        readonly property int commandSpace: packed ? Math.min(6, Math.floor(
            (groupSpace - taskGap + (fileWindows.iconView ? 0 : 28)) / (fileWindows.iconView ? 8 : 7))) : 0
        readonly property int commandWidth: 28 + commandSpace
        onToggleAddressChanged: if (toggleAddress && (address.activeFocus || address.edited)) pathOpen = true
        HeaderGroup {
            visible: chrome.packed && !theme.highContrast
            x: tabToolbar.x + headerNavigation.x - 3
            width: locationButton.x + locationButton.width + 6
        }
        HeaderGroup {
            visible: chrome.packed && !theme.highContrast
            x: tabToolbar.x + headerNavigation.x + viewToolsSlot.x - 3
            width: viewToolsSlot.width + 6
        }
        ToolbarSymbol {
            id: sidebarButton
            visible: chrome.unified
            // Align the standalone toggle with the favorite button below it.
            x: chrome.splitNavigation ? chrome.leadingWidth - 8 - chrome.sidebarFrameWidth - width : historyPair.x - width
            anchors.verticalCenter: parent.verticalCenter
            width: chrome.historyWidth
            glyph: chrome.collapsed ? "sidebarClosed" : "sidebar"
            text: toggleSidebar.text
            enabled: toggleSidebar.enabled
            hintText: text + " (Ctrl+Alt+S)"
            onClicked: toggleSidebar.trigger()
        }
        displayCaption: headerTabs ? "" : browser.tabs[browser.activeTab]?.home
            ? qsTr("Home") : browser.tabs[browser.activeTab]?.title || root.title
        Binding on dragStart { when: chrome.headerTabs; value: tabToolbar.x + titleSpace.x }
        Binding on dragEnd { when: chrome.headerTabs; value: tabToolbar.x + titleSpace.x + titleSpace.width }
        targetWindow: root
        appearance: theme
        height: root.shortBrowser ? 28 : implicitHeight
        modalBlocked: root.chromeBlocked || placesDrawer.visible || actionsMenu.visible
    }
    onCompactWidthChanged: if (!compactWidth) {
        // Hand focus to the list before Qt restores the compact Places button.
        if (placesDrawer.activeFocus && !popupForAddress && !root.previewVisible && !chromeBlocked)
            focusFiles()
        placesDrawer.close()
        actionsMenu.returnFocusToList = actionsMenu.opened
        actionsMenu.close()
    }
    function fitToOutput() {
        if (compositorFitsWindow) return;
        const current = root.screen ? outputs.workAreas[root.screen.name] : null;
        const area = current || outputs.workArea;
        if (!area.width || visibility !== Window.Windowed) return;
        width = Math.min(width, Math.max(minimumWidth, area.width));
        height = Math.max(minimumHeight, Math.min(height, area.height));
    }
    Connections { target: outputs; function onWorkAreasChanged() { root.fitToOutput(); } }
    onScreenChanged: fitToOutput()
    onClosing: close => {
        if (fileTasks.mutating && !browser.closingReady) { close.accepted = false; closeTask.open(); return; }
        if (!browser.closingReady) { close.accepted = false; browser.shutdown(); return; }
        fileWindows.closeWindow(browser)
    }
    Connections {
        target: browser
        function onCloseReady() { root.close() }
        function onPathChanged() {
            const filterFocused = nameFilterInput.activeFocus
            root.nameFilterOpen = browser.nameFilter.length > 0
            if (filterFocused && !root.nameFilterOpen) Qt.callLater(root.focusFiles)
        }
    }
    onActiveChanged: {
        if (active && startInTrash) {
            Qt.callLater(function() {
                if (!root.active || !root.startInTrash) return
                root.startInTrash = false
                trashBrowser.open()
            })
        } else if (active) {
            Qt.callLater(trashBrowser.prepareStartupReview)
        } else {
            popupForAddress = null
            fileMenu.close()
            tabMenu.close()
            favoriteOrderMenu.close()
            favoriteList.cancelReorder()
            navigationHistory.close()
            iconSizeControl.popup.close()
            actionsMenu.close()
            placesDrawer.close()
            filePreview.cancelCopy()
            filePreview.pauseAnimation()
        }
    }
    onVisibleChanged: if (visible) fitToOutput()
    function focusFiles() { listing.forceActiveFocus(Qt.OtherFocusReason); }
    function revealMenuItem(menu) {
        if (!menu.opened) return
        const row = menu.itemAt(menu.currentIndex)
        if (!row || !row.visible) return
        const viewport = menu.contentItem
        viewport.forceLayout()
        viewport.positionViewAtIndex(menu.currentIndex, ListView.Contain)
        // Hidden entries can leave a partial row after the index-based scroll.
        const top = row.mapToItem(viewport, 0, 0).y
        if (top < 0) viewport.contentY += top
        else if (top + row.height > viewport.height)
            viewport.contentY += top + row.height - viewport.height
    }
    function focusMenuFrom(menu, start, direction) {
        for (let step = 0; step < menu.count; ++step) {
            const index = (start + step * direction + menu.count) % menu.count
            const item = menu.itemAt(index)
            if (!item || !item.text || !item.enabled || !item.visible) continue
            menu.currentIndex = index
            item.forceActiveFocus(Qt.TabFocusReason)
            Qt.callLater(root.revealMenuItem, menu)
            return
        }
    }
    function restoreTrashItem(itemId) {
        if (!fileTasks.restoreTrashItem(itemId)) return
        trashBrowser.close()
        Qt.callLater(root.focusFiles)
    }
    function openNameFilter(fromMenu = false) {
        nameFilterOpen = true
        Qt.callLater(() => {
            if (!nameFilterOpen || (!root.active && !fromMenu)) return
            nameFilterInput.forceActiveFocus(Qt.ShortcutFocusReason)
            nameFilterInput.selectAll()
        })
    }
    function closeNameFilter(restoreFocus) {
        nameFilterOpen = false
        browser.setNameFilter("")
        if (restoreFocus) focusFiles()
    }
    function changeView(icons, fromMenu = false) {
        if (fromMenu ? !menuAvailable : !canChangeView) return
        fileWindows.setIconView(icons)
        Qt.callLater(root.focusFiles)
    }
    function changeIconSize(size) {
        if (!canChangeView || !listing.iconView) return
        fileWindows.setIconSize(size)
        Qt.callLater(root.focusFiles)
    }
    function returnFromPlaces() {
        if (placesDrawer.visible) placesDrawer.close()
        else Qt.callLater(root.focusFiles)
    }
    function focusAddress() {
        if (shortBrowser && nameFilterOpen) closeNameFilter(false)
        if (chrome.toggleAddress) chrome.pathOpen = true
        address.forceActiveFocus(Qt.ShortcutFocusReason)
        address.selectAll()
    }
    property bool locateInPanel: false
    function locate(panel) {
        locateInPanel = !!panel
        const popup = placesDrawer.visible ? placesDrawer : actionsMenu.visible ? actionsMenu : null
        if (!popup) {
            if (panel) goPanel.open()
            else focusAddress()
            return
        }
        popupForAddress = popup
        popup.close()
    }
    function finishPopupLocate(popup) {
        if (popupForAddress !== popup) return false
        popupForAddress = null
        Qt.callLater(function() {
            if (root.active && !placesDrawer.visible && !actionsMenu.visible && !root.previewVisible && !root.chromeBlocked)
                root.locate(root.locateInPanel)
        })
        return true
    }
    readonly property string closeCommandLabel: browser.tabs.length > 1 ? qsTr("Close Tab") : qsTr("Close Window")
    function closeCurrentTab() {
        const focusWasInStrip = tabs.focusedTab !== null
        if (browser.tabs.length === 1) root.close()
        else if (browser.closeTab() && focusWasInStrip) tabs.focusTab(browser.activeTab)
    }
    readonly property bool canReopenTab: browser.canReopenClosedTab && !root.chromeBlocked
        && !root.previewVisible && !listing.Drag.active && !tabs.Drag.active
    function reopenTab(focusTab) {
        const restoreFocus = focusTab || tabs.focusedTab !== null || reopenTabButton.activeFocus
        if (browser.reopenClosedTab() && restoreFocus) tabs.focusTab(browser.activeTab)
    }
    function focusAfterFavoriteRemoval() {
        if (favoriteToggle.enabled) {
            favoriteToggle.forceActiveFocus(Qt.OtherFocusReason)
        } else if (placesDrawer.opened) {
            if (!sidebar.focusFirst()) places.forceActiveFocus(Qt.OtherFocusReason)
        } else {
            focusFiles()
        }
    }
    component ContextAction: MenuItem {
        required property bool included
        property Menu keyboardMenu: fileMenu
        visible: included
        height: included ? implicitHeight : 0

        function pressActionKey(event) {}
        Keys.onPressed: event => {
            const key = event.key
            if (key === Qt.Key_Up || key === Qt.Key_Down) {
                const direction = key === Qt.Key_Up ? -1 : 1
                root.focusMenuFrom(keyboardMenu, keyboardMenu.currentIndex + direction, direction)
                event.accepted = true
            } else if (key === Qt.Key_Home || key === Qt.Key_End) {
                const first = key === Qt.Key_Home
                root.focusMenuFrom(keyboardMenu, first ? 0 : keyboardMenu.count - 1, first ? 1 : -1)
                event.accepted = true
            } else {
                pressActionKey(event)
            }
        }
    }
    component FileActionMenu: Menu {
        id: panelMenu
        property bool followPointer: true
        property point lastPointerPosition: Qt.point(-1, -1)
        padding: 6
        background: Rectangle {
            radius: theme.tokens.radius.large
            color: theme.tokens.colors.panel
            border.color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
            // Track the fixed panel, not individual rows scrolling under a stationary pointer.
            HoverHandler {
                enabled: panelMenu.opened
                onPointChanged: {
                    const pos = point.scenePosition
                    if (pos.x === panelMenu.lastPointerPosition.x && pos.y === panelMenu.lastPointerPosition.y) return
                    panelMenu.lastPointerPosition = pos
                    if (!panelMenu.followPointer) return
                    const list = panelMenu.contentItem
                    const local = list.contentItem.mapFromItem(null, pos)
                    const index = list.indexAt(local.x, local.y)
                    if (index < 0 || index === panelMenu.currentIndex) return
                    const row = panelMenu.itemAt(index)
                    if (row?.enabled && row.visible && row.text) {
                        panelMenu.currentIndex = index
                        row.forceActiveFocus(Qt.MouseFocusReason)
                    }
                }
            }
            Repeater {
                model: theme.highContrast ? 0 : 6
                Rectangle {
                    required property int index
                    z: -1
                    anchors.fill: parent
                    anchors.margins: -1 - index
                    anchors.topMargin: -index
                    anchors.bottomMargin: -2 - index
                    radius: parent.radius + index + 1
                    color: "#07142440"
                }
            }
        }
    }
    component FileActionRow: ContextAction {
        id: menuRow
        property string hint: ""
        Accessible.description: hint
        horizontalPadding: 10
        verticalPadding: 3
        contentItem: ActionRowLabel { entry: menuRow; hint: menuRow.hint }
        background: ActionRowFill { entry: menuRow }
        hoverEnabled: false
    }
    component TabContextAction: FileActionRow {
        keyboardMenu: tabContext
        included: true
    }
    component ContentMenuAction: FileActionRow {
        required property Menu owner
        required property bool inputValid
        keyboardMenu: owner
        property bool terminalFolder: false
        property int row: -1
        property string handle: ""
        property int activationKey: 0

        function beginActivation(key) {
            cancelActivation()
            if (inputValid) {
                const receipt = fileOpener.inputReceipt()
                handle = terminalFolder ? fileOpener.beginTerminal(row, receipt)
                                        : fileOpener.beginDefault(row, receipt)
            }
            activationKey = key
        }
        function cancelActivation() {
            if (handle.length) fileOpener.cancelDefault()
            handle = ""
            activationKey = 0
        }
        function finishActivation() {
            const original = handle
            handle = ""
            activationKey = 0
            if (!original.length) return
            if (!inputValid) fileOpener.cancelDefault()
            else if (terminalFolder) fileOpener.finishTerminal(row, original, fileOpener.inputReceipt())
            else fileOpener.finishDefault(original, fileOpener.inputReceipt())
        }
        function isActivationKey(key) {
            return key === Qt.Key_Return || key === Qt.Key_Enter || key === Qt.Key_Space
        }

        onPressed: beginActivation(0)
        onClicked: if (!activationKey) finishActivation()
        onCanceled: cancelActivation()
        onActiveFocusChanged: if (!activeFocus && activationKey) cancelActivation()
        function pressActionKey(event) {
            if (!isActivationKey(event.key)) return
            event.accepted = true
            if (!event.isAutoRepeat) beginActivation(event.key)
        }
        Keys.onReleased: event => {
            if (!isActivationKey(event.key)) return
            event.accepted = true
            if (!event.isAutoRepeat && event.key === activationKey) {
                finishActivation()
                owner.dismiss()
            }
        }
        Accessible.onPressAction: {
            if (!inputValid) return
            cancelActivation()
            if (terminalFolder) fileOpener.showTerminal(row)
            else fileOpener.showSelected()
            owner.dismiss()
        }
    }
    // Keep the darker backing under the controls and blend only in the
    // space between their contact shadow and the column headings.
    component ColumnFade: Rectangle {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: (parent.height - 32) / 2
        gradient: Gradient {
            GradientStop { position: 0; color: "transparent" }
            GradientStop { position: 1; color: listing.listBase }
        }
    }
    component HeaderGroup: Luma.ToolbarSurface {
        appearance: theme
        emphasis: chrome.emphasis
        visible: chrome.unified && !theme.highContrast
        anchors.verticalCenter: parent.verticalCenter
    }
    component ToolbarFeedback: Rectangle {
        required property ToolButton button
        id: symbolBackground
        readonly property bool capsule: chrome.headerTabs && !theme.highContrast
        readonly property bool dark: theme.scheme === "dark"
        radius: capsule ? height / 2 : 7
        // Animate the wash independently of the keyboard focus ring.
        readonly property color wash: dark ? "white" : "#172135"
        property real strength: button.down ? (dark ? 0.23 : 0.17)
            : button.hovered ? (dark ? 0.13 : 0.09) : 0
        color: capsule ? Qt.rgba(wash.r, wash.g, wash.b, strength)
            : button.down ? theme.tokens.colors.sidebar
            : button.hovered ? theme.tokens.colors.surface : "transparent"
        Behavior on strength {
            enabled: symbolBackground.capsule && !theme.reduceMotion && !button.down
            NumberAnimation { duration: 85; easing.type: Easing.OutQuad }
        }
        border.width: button.visualFocus ? 2 : 0
        border.color: theme.tokens.colors.focus
    }
    component ToolbarSymbol: ToolButton {
        id: control
        required property string glyph
        implicitWidth: root.shortBrowser ? 26
            : chrome.denseHeader && (parent === tabToolbar || parent === restoreSlot) ? 26
            : chrome.denseHeader && (parent === taskToolbar || parent === fileActionsSlot) ? 28
            : chrome.single && (parent === taskToolbar || parent === fileActionsSlot) ? chrome.taskWidth
            : chrome.packed ? chrome.commandWidth : 32
        implicitHeight: root.shortBrowser ? 24 : 28
        padding: 0
        hoverEnabled: true
        Accessible.name: text
        property color glyphInk: chrome.headerTabs && !hovered ? chrome.captionInk : theme.tokens.colors.text
        property string hintText: Accessible.name
        property bool hintEnabled: !actionsMenu.visible
        readonly property alias hintVisible: toolbarHint.visible
        Luma.WindowHint {
            id: toolbarHint
            appearance: theme
            visible: !goPanel.visible && control.hovered && !control.down && control.hintEnabled
            text: visible || control.hovered ? control.hintText : ""
        }
        background: ToolbarFeedback { button: control }
        contentItem: Item {
            ToolbarGlyph {
                anchors.centerIn: parent
                ink: control.enabled ? control.glyphInk : theme.tokens.colors.disabled
                cutout: theme.tokens.colors.panel
                symbol: control.glyph
            }
        }
    }
    component ToolbarPicker: ComboBox {
        id: picker
        implicitHeight: 28
        property int labelWidth: 100
        property bool sizePicker: false
        // Leave the current folder readable next to the icon-size picker.
        readonly property bool symbolOnly: chrome.packed
            || (sizePicker && chrome.tabbedNavigation && root.width < 880)
        palette.buttonText: !enabled ? theme.tokens.colors.disabled
            : picker.symbolOnly && !hovered ? chrome.captionInk : theme.tokens.colors.text
        Accessible.description: displayText
        implicitWidth: picker.symbolOnly ? chrome.commandWidth : labelWidth
        popup.width: Math.max(labelWidth, width)
        hoverEnabled: true
        leftPadding: picker.symbolOnly ? 0 : 9
        rightPadding: picker.symbolOnly ? 0 : 24
        Luma.WindowHint {
            appearance: theme
            visible: !goPanel.visible && picker.hovered && !picker.down
            text: visible || picker.hovered ? picker.Accessible.name + " · " + picker.displayText : ""
        }
        background: Rectangle {
            radius: 8
            color: picker.down ? theme.tokens.colors.sidebar
                : picker.hovered ? theme.tokens.colors.surface
                : picker.symbolOnly || chrome.navigationOnly && viewTools.inlineTools ? "transparent" : theme.tokens.colors.panel
            border.width: picker.visualFocus ? 2 : theme.highContrast ? 1 : 0
            border.color: picker.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Label {
            text: picker.symbolOnly ? "" : picker.displayText
            Row {
                visible: picker.symbolOnly
                anchors.centerIn: parent
                spacing: 2
                Column {
                    anchors.verticalCenter: parent.verticalCenter
                    spacing: 2
                    Repeater {
                        model: !picker.sizePicker ? 3 : 1
                        Rectangle {
                            required property int index
                            width: !picker.sizePicker ? 11 - 3 * index : 7 + picker.currentIndex * 2
                            height: !picker.sizePicker ? 1.5 : width
                            radius: !picker.sizePicker ? 0.75 : 2
                            color: !picker.sizePicker ? picker.palette.buttonText : "transparent"
                            border.color: picker.palette.buttonText
                            border.width: !picker.sizePicker ? 0 : 1.5
                        }
                    }
                }
                Item {
                    width: 8; height: 6
                    anchors.verticalCenter: parent.verticalCenter
                    Repeater {
                        model: 2
                        Rectangle {
                            required property int index
                            x: index * 3; y: 2
                            width: 5; height: 1.5; radius: 0.75
                            rotation: index ? -45 : 45
                            color: picker.palette.buttonText
                        }
                    }
                }
            }
            color: picker.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        indicator: Item {
            visible: !picker.symbolOnly
            x: picker.width - width - 8
            y: (picker.height - height) / 2
            width: 10
            height: 12
            Repeater {
                model: 4
                Rectangle {
                    required property int index
                    x: index % 2 ? 4 : 0
                    y: index < 2 ? 2 : 9
                    width: 6
                    height: 1.5
                    radius: 0.75
                    rotation: index === 0 || index === 3 ? -40 : 40
                    color: theme.tokens.colors.muted
                }
            }
        }
    }
    component HistoryButton: ToolbarSymbol {
        BackTap { enabled: chrome.unified && navigationBack.enabled }
        ForwardTap { enabled: chrome.unified && navigationForward.enabled }
        glyph: backwards ? "back" : "forward"
        id: button
        required property bool backwards
        property string pressRevision: ""
        visible: !root.shortBrowser
        enabled: backwards ? browser.canBack : browser.canForward
        text: backwards ? "‹" : "›"
        Accessible.name: backwards ? qsTr("Back") : qsTr("Forward")
        hintEnabled: !navigationHistory.visible
        hintText: backwards ? qsTr("Back · Hold for history") : qsTr("Forward · Hold for history")
        onPressed: pressRevision = browser.navigationRevision
        onClicked: {
            const current = !pressRevision || pressRevision === browser.navigationRevision
            pressRevision = ""
            if (!current) return
            Qt.callLater(root.focusFiles)
            if (backwards) browser.back()
            else browser.forward()
        }
        onCanceled: pressRevision = ""
        onPressAndHold: {
            if (pressRevision === browser.navigationRevision) navigationHistory.openFor(backwards, button)
        }
        Keys.onPressed: event => {
            if (event.key !== Qt.Key_Menu && (event.key !== Qt.Key_F10 || event.modifiers !== Qt.ShiftModifier)) return
            if (!event.isAutoRepeat) navigationHistory.openFor(backwards, button)
            event.accepted = true
        }
        TapHandler {
            acceptedButtons: Qt.RightButton
            property string revision: ""
            onPressedChanged: if (pressed) revision = browser.navigationRevision
            onTapped: if (revision === browser.navigationRevision) navigationHistory.openFor(button.backwards, button)
        }
    }
    Popup {
        id: navigationHistory
        parent: Overlay.overlay
        popupType: Popup.Item
        margins: 4
        padding: 4
        focus: true
        modal: true
        dim: false
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        width: Math.min(432, parent.width - 2 * margins)
        height: Math.min(entries.length * entryHeight + historyFilter.height + 4 + 2 * padding,
                         320, parent.height - 2 * margins)
        readonly property int entryHeight: 32
        property var entries: []
        readonly property var matches: {
            const query = historyFilter.text.trim().toLowerCase()
            return query ? entries.filter(entry => entry.path.toLowerCase().includes(query)) : entries
        }
        property string revision: ""
        property bool backwards: false
        property bool visited: false

        function openFor(back, anchor) {
            if (!root.active || root.chromeBlocked || placesDrawer.visible || actionsMenu.visible
                    || root.previewVisible || listing.Drag.active || tabs.Drag.active) return
            const choices = browser.historyEntries(back)
            if (!choices.length) return
            const point = anchor.mapToItem(parent, 0, anchor.height)
            entries = choices
            backwards = back
            revision = browser.navigationRevision
            visited = false
            x = Math.max(margins, Math.min(point.x, parent.width - width - margins))
            y = Math.max(margins, Math.min(point.y, parent.height - height - margins))
            historyList.currentIndex = 0
            open()
        }
        function visit(index) {
            if (!opened || !root.active || revision !== browser.navigationRevision) return
            const entry = matches[index]
            if (!entry) return
            visited = true
            if (!browser.visitHistory(revision, entry.position)) visited = false
            close()
        }
        onOpened: historyList.moveTo(0)
        onClosed: {
            historyFilter.clear()
            entries = []
            revision = ""
            if (visited && root.active) Qt.callLater(root.focusFiles)
        }
        Connections {
            target: browser
            enabled: navigationHistory.visible
            function onPathChanged() { navigationHistory.close() }
        }
        contentItem: Item {
            TextField {
                id: historyFilter
                anchors.left: parent.left
                anchors.right: parent.right
                placeholderText: qsTr("Filter history by path")
                Accessible.name: placeholderText
                onTextEdited: historyList.positionViewAtBeginning()
                Keys.onPressed: event => {
                    if (inputMethodComposing) return
                    switch (event.key) {
                    case Qt.Key_Down:
                    case Qt.Key_Tab:
                        historyList.moveTo(0)
                        break
                    case Qt.Key_Up:
                    case Qt.Key_Backtab:
                        historyList.moveTo(historyList.count - 1)
                        break
                    case Qt.Key_Return:
                    case Qt.Key_Enter:
                        if (!event.isAutoRepeat) navigationHistory.visit(0)
                        break
                    default: return
                    }
                    event.accepted = true
                }
            }
            Label {
                anchors.top: historyList.top
                anchors.left: parent.left
                anchors.leftMargin: 8
                height: navigationHistory.entryHeight
                visible: historyList.count === 0
                text: qsTr("No matching locations")
                verticalAlignment: Text.AlignVCenter
            }
            ListView {
                id: historyList
                anchors.top: historyFilter.bottom
                anchors.topMargin: 4
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                clip: true
                keyNavigationEnabled: false
                model: navigationHistory.matches
                boundsBehavior: Flickable.StopAtBounds
                Accessible.role: Accessible.List
                Accessible.name: navigationHistory.backwards ? qsTr("Back history") : qsTr("Forward history")
                ScrollBar.vertical: ScrollBar {}
                function moveTo(index) {
                    if (count === 0) return
                    currentIndex = Math.max(0, Math.min(index, count - 1))
                    positionViewAtIndex(currentIndex, ListView.Contain)
                    forceLayout()
                    if (currentItem) currentItem.forceActiveFocus(Qt.TabFocusReason)
                }
                Keys.onPressed: event => {
                    if (event.key === Qt.Key_F && event.modifiers === Qt.ControlModifier) {
                        if (!event.isAutoRepeat) historyFilter.forceActiveFocus(Qt.ShortcutFocusReason)
                        event.accepted = true
                        return
                    }
                    let index = currentIndex
                    const page = Math.max(1, Math.floor(height / navigationHistory.entryHeight))
                    switch (event.key) {
                    case Qt.Key_Tab:
                    case Qt.Key_Backtab:
                        historyFilter.forceActiveFocus(Qt.TabFocusReason)
                        event.accepted = true
                        return
                    case Qt.Key_Up: index--; break
                    case Qt.Key_Down: index++; break
                    case Qt.Key_Home: index = 0; break
                    case Qt.Key_End: index = count - 1; break
                    case Qt.Key_PageUp: index -= page; break
                    case Qt.Key_PageDown: index += page; break
                    case Qt.Key_Return:
                    case Qt.Key_Enter:
                        if (!event.isAutoRepeat) navigationHistory.visit(index)
                        event.accepted = true
                        return
                    default: return
                    }
                    event.accepted = true
                    moveTo(index)
                }
                delegate: ItemDelegate {
                    id: entry
                    required property int index
                    required property var modelData
                    width: historyList.width - (historyList.ScrollBar.vertical.visible ? historyList.ScrollBar.vertical.width : 0)
                    height: navigationHistory.entryHeight
                    text: modelData.path
                    highlighted: ListView.isCurrentItem
                    Accessible.role: Accessible.ListItem
                    Accessible.name: text
                    Accessible.selectable: true
                    Accessible.selected: highlighted
                    Accessible.onPressAction: navigationHistory.visit(index)
                    onClicked: navigationHistory.visit(index)
                    contentItem: Label {
                        text: entry.text
                        textFormat: Text.PlainText
                        elide: Text.ElideMiddle
                        verticalAlignment: Text.AlignVCenter
                        color: entry.highlighted ? entry.palette.highlightedText : entry.palette.text
                        Accessible.ignored: true
                    }
                }
            }
        }
    }
    function restoreTabMenuFocus(identity) {
        if (!root.active || root.chromeBlocked || root.previewVisible) return
        const index = browser.tabs.findIndex(entry => entry.id === identity)
        if (root.shortBrowser && tabPicker.visible) tabPicker.forceActiveFocus(Qt.OtherFocusReason)
        else if (!root.shortBrowser && index >= 0) tabs.focusTab(index)
        else root.focusFiles()
    }
    FileActionMenu {
        id: tabContext
        onAvailableHeightChanged: Qt.callLater(root.revealMenuItem, tabContext)
        popupType: Popup.Item
        margins: 8
        width: Math.min(256, root.width - 16)
        height: Math.min(implicitHeight, root.contentItem.height - 16)
        property int target: 0
        property var openedOrder: []
        readonly property var order: browser.tabs.map(entry => entry.id)
        readonly property bool current: tabs.canReorder && !tabs.Drag.active && order.includes(target)
            && order.length === openedOrder.length && order.every((id, index) => id === openedOrder[index])

        function openFor(identity, anchor) {
            if (visible || !tabs.canReorder || tabs.Drag.active || !order.includes(identity)) return
            target = identity
            openedOrder = order
            popup(root.contentItem, anchor.mapToItem(root.contentItem, 0, anchor.height))
        }
        function closeTabs(rightOnly) {
            if (current) browser.closeOtherTabs(target, rightOnly)
        }
        onCurrentChanged: if (visible && !current) close()
        onOpened: root.focusMenuFrom(tabContext, 0, 1)
        onClosed: Qt.callLater(() => {
            if (visible) return
            const previous = target
            target = 0
            openedOrder = []
            if (!tabMoveTargets.visible) root.restoreTabMenuFocus(previous)
        })

        TabContextAction {
            id: closeOtherTabs
            text: qsTr("Close Other Tabs")
            enabled: tabContext.current
            onTriggered: tabContext.closeTabs(false)
        }
        TabContextAction {
            id: closeRightTabs
            text: qsTr("Close Tabs to the Right")
            enabled: tabContext.current && tabContext.order.indexOf(tabContext.target) < tabContext.order.length - 1
            onTriggered: tabContext.closeTabs(true)
        }
        TabContextAction {
            id: closeNamedTab
            text: qsTr("Close Tab")
            // Ctrl+W always acts on the active tab, even when another tab was targeted.
            hint: tabContext.target === browser.activeTabId ? "Ctrl+W" : ""
            enabled: tabContext.current
            onTriggered: {
                if (tabContext.current && browser.closeTabById(tabContext.target))
                    tabContext.target = browser.activeTabId
            }
        }
        MenuSeparator {}
        TabContextAction {
            id: duplicateTabAction
            text: qsTr("Duplicate Tab")
            enabled: tabContext.current && browser.canAddTab
            onTriggered: {
                if (tabContext.current && browser.duplicateTab(tabContext.target))
                    tabContext.target = browser.activeTabId
            }
        }
        TabContextAction {
            id: moveExistingTab
            text: qsTr("Move Tab to Existing Window…")
            included: fileWindows.windowCount > 1 && tabContext.order.length > 1
            enabled: tabContext.current
            onTriggered: {
                if (!tabContext.current) return
                Qt.callLater(tabMoveTargets.openFor, tabContext.target, tabContext.openedOrder,
                             Qt.point(tabContext.x, tabContext.y))
                tabContext.close()
            }
        }
        TabContextAction {
            id: moveTabWindow
            text: qsTr("Move Tab to New Window")
            enabled: tabContext.current
            onTriggered: if (tabContext.current) fileWindows.moveTabToNewWindow(browser, tabContext.target)
        }
    }
    FileActionMenu {
        id: tabMoveTargets
        onAvailableHeightChanged: Qt.callLater(root.revealMenuItem, tabMoveTargets)
        popupType: Popup.Item
        margins: 8
        width: Math.min(360, root.width - 16)
        height: Math.min(implicitHeight, root.contentItem.height - 16)
        property int target: 0
        property var openedOrder: []
        property var destinations: []
        readonly property bool current: tabs.canReorder && !tabs.Drag.active && tabContext.order.includes(target)
            && tabContext.order.length > 1 && tabContext.order.length === openedOrder.length
            && tabContext.order.every((id, index) => id === openedOrder[index])

        function openFor(identity, order, point) {
            target = identity
            openedOrder = order
            if (!current) return
            destinations = fileWindows.tabMoveDestinations(browser)
            if (destinations.length) popup(root.contentItem, point)
        }
        onCurrentChanged: if (visible && !current) close()
        onOpened: root.focusMenuFrom(tabMoveTargets, 0, 1)
        onClosed: Qt.callLater(() => {
            if (visible) return
            const previous = target
            target = 0
            openedOrder = []
            destinations = []
            root.restoreTabMenuFocus(previous)
        })
        Connections {
            target: fileWindows
            enabled: tabMoveTargets.visible
            function onWindowListChanged() { tabMoveTargets.close() }
        }
        Instantiator {
            model: tabMoveTargets.destinations
            onObjectAdded: (index, item) => tabMoveTargets.insertItem(index, item)
            onObjectRemoved: (index, item) => tabMoveTargets.removeItem(item)
            delegate: FileActionRow {
                id: moveTarget
                required property var modelData
                readonly property string location: modelData.repeated
                    ? qsTr("%1 (Window %2)").arg(modelData.path).arg(modelData.slot) : modelData.path
                text: modelData.available ? location : qsTr("%1 (No room for another tab)").arg(location)
                included: true
                keyboardMenu: tabMoveTargets
                enabled: modelData.available && tabMoveTargets.current
                onTriggered: {
                    if (tabMoveTargets.current && fileWindows.moveTabToWindow(browser, tabMoveTargets.target, modelData.id))
                        tabMoveTargets.target = browser.activeTabId
                }
                contentItem: Label {
                    text: moveTarget.text
                    textFormat: Text.PlainText
                    elide: Text.ElideMiddle
                    color: !moveTarget.enabled ? theme.tokens.colors.disabled
                        : moveTarget.highlighted || moveTarget.down ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                }
            }
        }
    }
    FileActionMenu {
        id: fileMenu
        popupType: Popup.Item
        margins: 8
        width: Math.min(256, root.width - 16)
        height: Math.min(implicitHeight, root.contentItem.height - 16)
        onAvailableHeightChanged: Qt.callLater(revealCurrent)
        property int row: -1
        property int directoryGeneration: -1
        property var originalSelection: []
        property var actions: ({})
        readonly property bool backgroundMenu: row === -1

        function revealCurrent() { root.revealMenuItem(fileMenu) }

        function openAt(index, point) {
            if (!root.active || root.chromeBlocked || root.previewVisible || browser.busy || listing.Drag.active)
                return
            const options = index === -1 ? {} : browser.menuActions(index)
            if (index !== -1 && options.transfer === undefined) return
            defaultOpen.cancelActivation()
            folderTerminal.cancelActivation()
            nameJump.clear()
            root.focusFiles()
            row = index
            actions = options
            originalSelection = index < 0 ? [] : browser.selectedRows
            directoryGeneration = browser.generation
            detailHint.dismiss()
            popup(listing, point)
        }

        function current() {
            if (!root.active || browser.busy || directoryGeneration !== browser.generation) return false
            if (backgroundMenu) return true
            const selected = browser.selectedRows
            return selected.length === originalSelection.length
                && selected.every((index, position) => index === originalSelection[position])
        }

        Connections {
            target: browser
            enabled: fileMenu.visible
            function onChanged() { if (!fileMenu.current()) fileMenu.close() }
            function onPathChanged() { fileMenu.close() }
        }
        onOpened: root.focusMenuFrom(fileMenu, 0, 1)
        onClosed: Qt.callLater(() => {
            if (visible) return
            defaultOpen.cancelActivation()
            folderTerminal.cancelActivation()
            directoryGeneration = -1
            originalSelection = []
            actions = ({})
            if (root.active && !root.chromeBlocked && !root.previewVisible)
                root.focusFiles()
        })

        FileActionRow {
            text: "Open Folder"
            included: fileMenu.actions.folder === true && !fileMenu.backgroundMenu
            enabled: fileMenu.actions.readable === true
            onTriggered: if (fileMenu.current()) fileOpener.activateFolder(fileMenu.row)
        }
        FileActionRow {
            text: "Open in New Tab"
            included: fileMenu.actions.folder === true && !fileMenu.backgroundMenu
            enabled: fileMenu.actions.openInNewTab === true
            onTriggered: if (fileMenu.current()) browser.openFolderTab(fileMenu.row)
        }
        FileActionRow {
            text: fileMenu.actions.backgroundTabCount === 1 ? qsTr("Open in Background Tab") : qsTr("Open in Background Tabs")
            included: !fileMenu.backgroundMenu && fileMenu.actions.backgroundTabCount > 0
            enabled: fileMenu.actions.openInBackgroundTabs === true
            onTriggered: if (fileMenu.current()) browser.openFolderTab(fileMenu.row, true)
        }
        FileActionRow {
            text: qsTr("Open in New Window")
            included: fileMenu.actions.folder === true && !fileMenu.backgroundMenu
            enabled: fileMenu.actions.openInNewWindow === true
            onTriggered: if (fileMenu.current()) fileWindows.openFolderWindow(browser, fileMenu.row)
        }
        FileActionRow {
            text: fileMenu.actions.favoritePresent === true ? qsTr("Remove from Favorites") : qsTr("Add to Favorites")
            included: fileMenu.actions.favoriteAction === true
            onTriggered: if (fileMenu.current()) browser.setFolderFavorite(
                fileMenu.row, fileMenu.actions.favoritePresent !== true)
        }
        ContentMenuAction {
            id: defaultOpen
            owner: fileMenu
            inputValid: fileMenu.current()
            row: fileMenu.row
            text: "Open"
            included: fileMenu.actions.openWith === true && !fileMenu.backgroundMenu
        }
        FileActionRow {
            text: "Quick Preview"
            hint: "Space"
            included: fileMenu.actions.preview === true && !fileMenu.backgroundMenu
            onTriggered: if (fileMenu.current()) filePreview.showSelected()
        }
        FileActionRow {
            text: qsTr("Open With…")
            hint: root.commandHint(openWithAction)
            included: fileMenu.actions.openWith === true && !fileMenu.backgroundMenu
            onTriggered: if (fileMenu.current()) fileOpener.showSelected()
        }
        FileActionRow {
            text: showOriginalAction.text
            included: fileMenu.actions.original === true && !fileMenu.backgroundMenu
            enabled: showOriginalAction.enabled
            onTriggered: if (fileMenu.current()) showOriginalAction.trigger()
        }
        MenuSeparator {
            readonly property bool included: !fileMenu.backgroundMenu && (fileMenu.actions.folder === true
                                             || fileMenu.actions.preview === true || fileMenu.actions.openWith === true
                                             || fileMenu.actions.original === true)
            visible: included
            height: included ? implicitHeight : 0
        }
        FileActionRow {
            text: "Copy"
            hint: root.commandHint(copyFilesAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true
            onTriggered: if (fileMenu.current()) fileTasks.copyFiles()
        }
        FileActionRow {
            text: "Cut"
            hint: root.commandHint(cutFilesAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true && cutFilesAction.enabled
            onTriggered: if (fileMenu.current()) fileTasks.cutFiles()
        }
        FileActionRow {
            text: qsTr("Duplicate")
            hint: root.commandHint(duplicateAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true && duplicateAction.enabled
            onTriggered: if (fileMenu.current()) duplicateAction.trigger()
        }
        FileActionRow {
            text: "Paste Into Folder"
            included: !fileMenu.backgroundMenu && fileMenu.actions.folder === true
            enabled: fileMenu.actions.pasteInto === true && fileClipboard.available
            onTriggered: if (fileMenu.current()) fileTasks.pasteIntoFolder(fileMenu.row, fileMenu.directoryGeneration)
        }
        FileActionRow {
            text: renameAction.text
            hint: root.commandHint(renameAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true && renameAction.enabled
            onTriggered: if (fileMenu.current()) renameAction.trigger()
        }
        FileActionRow {
            text: "Move to Trash…"
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true && browser.canCreateFolder
            onTriggered: if (fileMenu.current()) root.taskDialog("trash")
        }
        FileActionRow {
            text: qsTr("New Folder…")
            hint: root.commandHint(newFolderAction)
            included: fileMenu.backgroundMenu
            enabled: browser.canCreateFolder
            onTriggered: if (fileMenu.current()) root.taskDialog("mkdir")
        }
        FileActionRow {
            text: "Paste"
            hint: root.commandHint(pasteFilesAction)
            included: fileMenu.backgroundMenu
            enabled: pasteFilesAction.enabled
            onTriggered: if (fileMenu.current()) fileTasks.pasteFiles()
        }
        FileActionRow {
            text: "Refresh"
            hint: "Ctrl+R"
            included: fileMenu.backgroundMenu
            onTriggered: if (fileMenu.current()) browser.refresh()
        }
        FileActionRow {
            text: fileMenu.backgroundMenu ? "Copy Folder Path" : "Copy Path"
            included: true
            onTriggered: if (fileMenu.current()) fileTasks.copyLocations(fileMenu.backgroundMenu, false)
        }
        FileActionRow {
            text: fileMenu.backgroundMenu ? "Copy Folder URL" : "Copy File URL"
            included: true
            onTriggered: if (fileMenu.current()) fileTasks.copyLocations(fileMenu.backgroundMenu, true)
        }
        ContentMenuAction {
            id: folderTerminal
            owner: fileMenu
            inputValid: fileMenu.current() && enabled
            row: fileMenu.row
            terminalFolder: true
            text: qsTr("Open in Terminal")
            included: fileMenu.backgroundMenu || fileMenu.actions.folder === true
            enabled: fileMenu.backgroundMenu ? browser.canOpenTerminal : fileMenu.actions.openInTerminal === true
        }
        FileActionRow {
            text: propertiesAction.text
            hint: root.commandHint(propertiesAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true && propertiesAction.enabled
            onTriggered: if (fileMenu.current()) propertiesAction.trigger()
        }
    }
    component FileDropArea: DropArea {
        id: area
        property string destinationKind: "row"
        property int destinationIndex: -1
        property int row: -1
        property int generation: -1
        property string mode: ""
        property bool breadcrumbBound: false
        property var boundRow: null
        property bool probeAttempted: false
        property bool checkingTarget: false
        property var probeSource: null
        property var rowAt: function(event) { return -1; }
        property var rowBounds: function(index) { return null; }
        readonly property bool showingTarget: containsDrag && mode.length > 0
            && (destinationKind === "place" || destinationKind === "breadcrumb"
                || destinationKind === "favorite" || generation === browser.generation)
        readonly property bool indexedTarget: destinationKind === "row" || destinationKind === "place"
        function indexAt(event) {
            return indexedTarget ? rowAt(event) : destinationIndex
        }
        function offersCopy(drag) {
            return !root.chromeBlocked && !root.previewVisible
                && drag.formats.indexOf("text/uri-list") >= 0 && (drag.supportedActions & Qt.CopyAction)
        }
        function clearTarget() {
            fileTasks.clearFileDrop(area)
            row = -1
            generation = -1
            mode = ""
        }
        function resetDrag() {
            if (checkingTarget && destinationKind === "tab") browser.cancelDropTabProbe(area)
            if (destinationKind === "favorite") browser.cancelDropFavoriteProbe(area)
            checkingTarget = false
            probeAttempted = false
            probeSource = null
            breadcrumbBound = false
            boundRow = null
            clearTarget()
        }
        function showTarget(index, action) {
            row = index
            generation = browser.generation
            mode = action
            if (destinationKind === "breadcrumb") breadcrumbBound = true
            if (indexedTarget) boundRow = {index: index, bounds: rowBounds(index)}
        }
        function updateTarget(drag, entering) {
            const index = indexAt(drag)
            const supported = offersCopy(drag)
            const bounds = boundRow && boundRow.bounds
            const sameRow = boundRow && (boundRow.index === index || (bounds
                && drag.x >= bounds.x && drag.x < bounds.x + bounds.width
                && drag.y >= bounds.y && drag.y < bounds.y + bounds.height))
            if (breadcrumbBound || sameRow) {
                // Moving inside a target does not select a replacement shown by a rescan.
                const loadingRow = sameRow && destinationKind === "row" && browser.busy
                if (!supported || (sameRow && !loadingRow && !fileTasks.fileDropTargetCurrent(area, destinationKind, index))) {
                    clearTarget()
                } else if (sameRow && !loadingRow && mode.length) {
                    row = index
                    generation = browser.generation
                }
                drag.accept(!loadingRow && mode.length ? Qt.CopyAction : Qt.IgnoreAction)
                return
            }
            boundRow = null
            const action = supported ? fileTasks.hoverFileDrop(area, destinationKind, index, drag.source || null) : ""
            if (action.length) {
                showTarget(index, action)
                drag.accept(Qt.CopyAction)
            } else {
                clearTarget()
                if (supported && !probeAttempted && (destinationKind === "tab" || destinationKind === "favorite")) {
                    probeAttempted = true
                    probeSource = drag.source || null
                    checkingTarget = true
                    const started = destinationKind === "tab" ? browser.probeDropTab(area, index)
                                                             : browser.probeDropFavorite(area, index)
                    if (!started) checkingTarget = false
                }
                // Keep receiving events during a probe or across an invalid row.
                if (supported && (entering || checkingTarget)) drag.accept(Qt.CopyAction)
                else drag.accepted = false
            }
        }
        function finishProbe(kind, index) {
            if (!checkingTarget || kind !== destinationKind || index !== destinationIndex) return
            checkingTarget = false
            if (containsDrag && !root.chromeBlocked && !root.previewVisible) {
                const action = fileTasks.hoverFileDrop(area, kind, index, probeSource)
                if (action.length) showTarget(-1, action)
            }
            probeSource = null
        }
        Connections {
            target: browser
            enabled: area.checkingTarget || (area.containsDrag
                && (area.destinationKind === "favorite" || area.destinationKind === "breadcrumb"
                    || area.destinationKind === "place"))
            function onTabDropProbeFinished(identity) {
                area.finishProbe("tab", identity)
            }
            function onFavoriteDropProbeFinished(targetArea, index) {
                if (targetArea === area) area.finishProbe("favorite", index)
            }
            function onPathChanged() {
                if (area.destinationKind === "favorite") area.resetDrag()
                if (area.destinationKind === "breadcrumb" || area.destinationKind === "place") area.clearTarget()
            }
            function onFavoritesChanged() {
                if (area.destinationKind === "favorite") area.resetDrag()
            }
            function onBreadcrumbTargetsChanged(depths) {
                if (area.destinationKind === "breadcrumb" && depths.includes(area.destinationIndex)) area.clearTarget()
            }
            function onPlaceTargetsChanged() {
                if (area.destinationKind === "place" && area.boundRow
                        && !fileTasks.fileDropTargetCurrent(area, "place", area.boundRow.index))
                    area.clearTarget()
            }
        }
        onEntered: drag => updateTarget(drag, true)
        onPositionChanged: drag => updateTarget(drag, false)
        onExited: resetDrag()
        onDropped: drop => {
            const bindingFormat = "application/x-luma-desktop-file-copy+json"
            const desktopCopy = drop.formats.indexOf(bindingFormat) >= 0
            if (offersCopy(drop) && fileTasks.dropFiles(area, destinationKind, indexAt(drop), drop.source || null,
                                                       drop.getDataAsArrayBuffer("text/uri-list"), desktopCopy,
                                                       desktopCopy ? drop.getDataAsArrayBuffer(bindingFormat) : new ArrayBuffer(0)))
                drop.accept(Qt.CopyAction)
            else drop.accepted = false
            resetDrag()
        }
    }
    Popup {
        id: goPanel
        parent: Overlay.overlay
        width: Math.min(540, parent.width - 16)
        height: Math.min(parent.height - 16, 86 + choices.length * 34 + (goFeedback.visible ? goFeedback.height + 4 : 0))
        x: Math.round((parent.width - width) / 2)
        y: Math.round(Math.min(parent.height / 5, (parent.height - height) / 2))
        padding: 12
        modal: true
        dim: false
        focus: true
        property var choices: []
        property bool checking: false
        property string failure: ""
        property bool completeWhenReady: false
        function reset() {
            checking = false
            failure = ""
            completeWhenReady = false
            goLookup.stop()
            browser.matchFolders("")
            choices = []
        }
        function complete(index) {
            if (index < 0 || index >= choices.length) return
            goDestination.text = choices[index]
            goDestination.cursorPosition = goDestination.length
            goDestination.forceActiveFocus()
            reset()
            goLookup.restart()
        }
        function submit(path) {
            if (checking || !path.length) return
            reset()
            goDestination.text = path
            goDestination.forceActiveFocus()
            checking = true
            browser.checkFolder(path)
        }
        onOpened: {
            goDestination.text = browser.path
            goDestination.forceActiveFocus()
            goDestination.selectAll()
        }
        onClosed: {
            reset()
            Qt.callLater(root.focusFiles)
        }
        Timer {
            id: goLookup
            interval: 100
            onTriggered: browser.matchFolders(goDestination.text)
        }
        Connections {
            target: browser
            function onFolderChecked(message) {
                if (!goPanel.visible || !goPanel.checking) return
                goPanel.checking = false
                if (!message.length) {
                    goPanel.close()
                    return
                }
                goPanel.failure = message
                goDestination.forceActiveFocus()
                goDestination.cursorPosition = goDestination.length
            }
            function onFolderMatches(names) {
                goPanel.choices = names
                goResults.currentIndex = -1
                if (goPanel.completeWhenReady) goPanel.complete(0)
            }
            function onPathChanged() { if (goPanel.visible) goPanel.close() }
        }
        background: Rectangle {
            radius: 16
            color: theme.tokens.colors.panel
            border.color: theme.tokens.colors.border
        }
        contentItem: Column {
            spacing: 4
            Label {
                id: goTitle
                text: qsTr("Go to Folder")
                font.bold: true
                leftPadding: 6
                height: 18
                color: theme.tokens.colors.text
            }
            TextField {
                id: goDestination
                width: parent.width
                height: 36
                leftPadding: 38
                selectByMouse: true
                Accessible.name: goTitle.text
                Accessible.description: goFeedback.visible ? goFeedback.text : ""
                color: theme.tokens.colors.text
                background: Rectangle {
                    radius: 9
                    color: theme.tokens.colors.surface
                    border.color: goPanel.failure.length ? theme.tokens.colors.error : theme.tokens.colors.focus
                    border.width: 2
                    Luma.PlatformIcon {
                        x: 9
                        anchors.verticalCenter: parent.verticalCenter
                        width: 22
                        height: 22
                        source: "../ui/icons/folder.png"
                    }
                }
                onTextEdited: {
                    goPanel.reset()
                    goLookup.restart()
                }
                Keys.onDownPressed: goResults.currentIndex = Math.min(goResults.count - 1, goResults.currentIndex + 1)
                Keys.onUpPressed: goResults.currentIndex = Math.max(-1, goResults.currentIndex - 1)
                Keys.onTabPressed: {
                    if (goResults.count) goPanel.complete(Math.max(0, goResults.currentIndex))
                    else goPanel.completeWhenReady = true
                }
                onAccepted: goPanel.submit(goResults.currentIndex < 0 ? text : goPanel.choices[goResults.currentIndex])
            }
            Label {
                id: goFeedback
                width: parent.width
                visible: goPanel.checking || goPanel.failure.length > 0
                leftPadding: 6
                wrapMode: Text.Wrap
                text: goPanel.checking ? qsTr("Finding path…") : goPanel.failure
                color: goPanel.checking ? theme.tokens.colors.muted : theme.tokens.colors.error
                textFormat: Text.PlainText
            }
            ListView {
                id: goResults
                width: parent.width
                height: goFeedback.visible ? 0 : Math.max(0, goPanel.availableHeight - 62)
                clip: true
                model: goPanel.choices
                delegate: ItemDelegate {
                    required property string modelData
                    required property int index
                    width: goResults.width
                    height: 34
                    focusPolicy: Qt.NoFocus
                    highlighted: goResults.currentIndex === index
                    background: Rectangle {
                        radius: 7
                        color: parent.highlighted ? theme.tokens.colors.accent
                            : parent.hovered ? theme.tokens.colors.selection : "transparent"
                    }
                    contentItem: Label {
                        text: parent.modelData
                        textFormat: Text.PlainText
                        elide: Text.ElideLeft
                        verticalAlignment: Text.AlignVCenter
                        color: parent.highlighted ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                    }
                    onClicked: goPanel.submit(modelData)
                }
            }
        }
    }
    Shortcut {
        sequence: "Ctrl+L"
        enabled: !placesDrawer.visible && !actionsMenu.visible
        onActivated: root.locate()
    }
    Shortcut {
        sequence: "Ctrl+Shift+G"
        enabled: !placesDrawer.visible && !actionsMenu.visible
        onActivated: root.locate(true)
    }
    Shortcut { sequence: "Ctrl+N"; onActivated: fileWindows.newWindow(browser) }
    Shortcut { sequence: "Ctrl+T"; onActivated: browser.newTab() }
    Shortcut { sequence: "Ctrl+Shift+T"; enabled: root.canReopenTab; onActivated: root.reopenTab(false) }
    Shortcut { sequence: "Ctrl+W"; onActivated: root.closeCurrentTab() }
    Shortcut { sequence: "Ctrl+Tab"; onActivated: browser.cycleTab(1) }
    Shortcut { sequence: "Ctrl+Shift+Tab"; onActivated: browser.cycleTab(-1) }
    Shortcut {
        sequence: "Ctrl+Shift+F"
        enabled: tabPicker.visible && root.canChangeView && !listing.Drag.active && !tabs.Drag.active
        autoRepeat: false
        onActivated: tabPicker.openTabs(true)
    }
    Shortcut {
        id: navigationBack
        sequences: ["Back", "Ctrl+["]
        enabled: root.canChangeView && !browser.busy && browser.canBack
        autoRepeat: false
        onActivated: { browser.back(); root.focusFiles() }
    }
    component BackTap: TapHandler {
        acceptedButtons: Qt.BackButton | Qt.ExtraButton4
        enabled: navigationBack.enabled
        onTapped: navigationBack.activated()
    }
    BackTap { parent: root.contentItem }
    Shortcut {
        id: navigationForward
        sequences: ["Forward", "Ctrl+]"]
        enabled: root.canChangeView && !browser.busy && browser.canForward
        autoRepeat: false
        onActivated: { browser.forward(); root.focusFiles() }
    }
    component ForwardTap: TapHandler {
        acceptedButtons: Qt.ForwardButton | Qt.ExtraButton3
        enabled: navigationForward.enabled
        onTapped: navigationForward.activated()
    }
    ForwardTap { parent: root.contentItem }
    Shortcut {
        sequence: "Alt+Left"
        onActivated: {
            if (root.previewPanel && root.previewPanel.opened && root.previewPanel.activeFocus && filePreview.kind === "pdf")
                root.previewPanel.moveHistory(true)
            else
                browser.back()
        }
    }
    Shortcut {
        sequence: "Alt+Right"
        onActivated: {
            if (root.previewPanel && root.previewPanel.opened && root.previewPanel.activeFocus && filePreview.kind === "pdf")
                root.previewPanel.moveHistory(false)
            else
                browser.forward()
        }
    }
    Shortcut { sequence: "Ctrl+1"; enabled: root.canChangeView; autoRepeat: false; onActivated: root.changeView(true) }
    Shortcut { sequence: "Ctrl+2"; enabled: root.canChangeView; autoRepeat: false; onActivated: root.changeView(false) }
    Shortcut { sequence: "Ctrl+F"; enabled: root.canChangeView; autoRepeat: false; onActivated: root.openNameFilter() }
    Shortcut {
        sequence: "Alt+Shift+Left"
        autoRepeat: false
        enabled: browser.canBack
        onActivated: navigationHistory.openFor(true, root.shortBrowser ? up : back)
    }
    Shortcut {
        sequence: "Alt+Shift+Right"
        autoRepeat: false
        enabled: browser.canForward
        onActivated: navigationHistory.openFor(false, root.shortBrowser ? up : forward)
    }
    Shortcut { sequence: "Alt+Up"; onActivated: browser.up() }
    Shortcut { sequence: "Ctrl+R"; onActivated: browser.refresh() }
    Shortcut { sequence: "F5"; onActivated: browser.refresh() }
    Shortcut { sequence: "Ctrl+H"; onActivated: browser.setHidden(!browser.showHidden) }
    Shortcut {
        sequence: "Ctrl+D"
        enabled: browser.canToggleFavorite && listing.activeFocus && !root.chromeBlocked
        onActivated: browser.setCurrentFavorite(!browser.currentFavorite)
    }
    readonly property bool listShortcutEnabled: active && listing.activeFocus && !chromeBlocked
        && !root.previewVisible && !browser.busy && !listing.Drag.active
    Shortcut {
        sequence: "Ctrl+Space"
        enabled: root.listShortcutEnabled && browser.selectedRow >= 0
        autoRepeat: false
        onActivated: {
            nameJump.clear()
            browser.pick(browser.selectedRow, Qt.ControlModifier)
        }
    }
    Shortcut {
        sequence: "Ctrl+Shift+C"
        enabled: root.listShortcutEnabled
        autoRepeat: false
        onActivated: fileTasks.copyLocations(browser.selectedCount === 0, false)
    }
    Shortcut {
        sequence: "Ctrl+Alt+C"
        enabled: root.listShortcutEnabled
        autoRepeat: false
        onActivated: fileTasks.copyLocations(browser.selectedCount === 0, true)
    }
    Shortcut { sequence: "Ctrl+O"; enabled: browser.selectedCount > 0; onActivated: fileOpener.showSelected() }
    Shortcut {
        sequence: "Space"
        enabled: listing.activeFocus && browser.selectedCount > 0 && !filePreview.opened
        autoRepeat: false
        onActivated: {
            if (!nameJump.extendWithSpace())
                filePreview.showSelected()
        }
    }
    component PreviewButton: Button {
        hoverEnabled: true
        background: Rectangle {
            implicitWidth: 64
            implicitHeight: root.height < 240 ? 22 : 26
            radius: height / 2
            color: parent.down ? theme.tokens.colors.selection
                : parent.hovered && parent.enabled ? theme.tokens.colors.sidebar : theme.tokens.colors.surface
            border.width: parent.visualFocus ? 2 : 1
            border.color: parent.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
    }
    component PreviewArrow: Item {
        required property string symbol
        ToolbarGlyph {
            anchors.centerIn: parent
            symbol: parent.symbol
            ink: enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
            cutout: theme.tokens.colors.surface
        }
    }
    // Build the reader on first use and keep its settings for this window.
    property var previewPanel: null
    readonly property bool previewVisible: previewPanel !== null && previewPanel.visible
    Component { id: previewFactory; PreviewPanel {} }
    component PreviewPanel: FileTaskDialog {
        id: previewDialog
        function moveHistory(backwards) { previewImageScroll.moveHistory(backwards) }
        function diagnostics(box, rotatedBox) {
            return {
                previewVisible: previewDialog.visible, previewOpened: previewDialog.opened, previewTextLength: previewText.text.length, previewTextPrefix: previewDialog.textFind ? previewText.text.slice(0,512) : "", previewReadOnly: previewText.readOnly, previewTextFormat: previewText.textFormat,
                previewPdfPageText: box(previewPdfPageText), previewPdfCopyText: box(previewPdfCopyText),
                previewPdfRecognize: previewPdfRecognize.visible ? box(previewPdfRecognize) : ({}),
                previewPdfTextRecognized: previewDialog.pdfPageTextView.recognized,
                previewPdfPageTextOpen: previewDialog.pdfPageTextOpen,
                previewPdfPageTextMessage: previewDialog.pdfPageTextView.message,
                previewImageStatus: previewImage.status, previewZoom: previewDialog.zoom, previewZoomIn: box(previewZoomIn), previewFit: box(previewFit),
                previewImageScroll: {x: previewImageScroll.contentX, y: previewImageScroll.contentY,
                    width: previewImageScroll.contentWidth, height: previewImageScroll.contentHeight, moving: previewImageScroll.moving,
                    pointerPannable: previewImageScroll.pointerPannable, pointerPanning: previewPointerPan.panning},
                previewImagePainted: {width:previewImage.paintedWidth,height:previewImage.paintedHeight}, previewImageSize: {width: previewImage.sourceSize.width,height: previewImage.sourceSize.height}, previewViewport: box(previewViewport),
                previewRotate: box(previewRotate), previewPdfRotation: previewImage.rotation,
                previewPdfFit: box(previewPdfFit), previewPdfFitMode: previewDialog.pdfFitMode, previewPdfFitsWidth: previewDialog.fitPdfWidth,
                previewContents: box(previewContents), previewOutlineOpen: previewDialog.outlineOpen,
                previewOutline: box(pdfOutline), previewOutlineIndex: pdfOutline.currentIndex,
                previewOutlineEntry: pdfOutline.currentItem ? box(pdfOutline.currentItem) : ({}), previewOutlineStatus: outlineNotice.text,
                previewPosition: previewPosition.visible ? previewPosition.text : "",
                previewNext: box(previewNext), previewPrevious: box(previewPrevious), previewPageNext: box(previewPageNext), previewPagePrevious: box(previewPagePrevious), previewRetry: box(previewRetry), previewCopyImage: box(previewCopyImage), previewAnimation: previewAnimation.visible ? box(previewAnimation) : ({}), previewClose: box(previewDialog.standardButton(Dialog.Close)),
                previewPageNumber: box(previewPageNumber), previewPageNumberVisible: previewPageNumber.visible,
                previewPageNumberText: previewPageNumber.text, previewPageNumberError: previewPageNumber.errorText,
                previewPdfLink: rotatedBox(pdfPageLinks.itemAt(0)),
                previewPdfBack: box(previewPdfBack), previewPdfForward: box(previewPdfForward),
                previewPassword: box(pdfPassword),
                previewPasswordPrompt: pdfPassword.visible ? pdfPassword.placeholderText : "",
                previewFind: box(previewFind), previewFindPrevious: box(findPrevious), previewFindOpen: previewDialog.findOpen,
                previewFindStatus: findStatus.text,
                previewFindQuery: findQuery.visible ? box(findQuery) : ({}),
                previewFrame: previewDialog.visible ? box(previewDialog.background) : ({}),
                previewTools: previewTools.visible ? box(previewTools) : ({}), previewToolsOpen: previewDialog.toolsOpen,
                previewToolsViewport: shortToolsScroll.visible ? box(shortToolsScroll) : ({}),
                previewOpenWith: previewDialog.visible ? box(previewOpenWith) : ({}),
                previewWrap: box(previewWrap), previewTextWrapped: previewWrap.checked,
                previewTextContentWidth: previewTextScroll.contentWidth,
                previewTextMatch: {start: previewText.selectionStart, end: previewText.selectionEnd,
                    x: previewText.x + previewText.positionToRectangle(previewText.selectionStart).x,
                    y: previewText.y + previewText.positionToRectangle(previewText.selectionStart).y,
                    height: previewText.positionToRectangle(previewText.selectionStart).height,
                    scrollX: previewTextScroll.contentItem.contentX,
                    scrollY: previewTextScroll.contentItem.contentY}
            }
        }
        readonly property string positionLabel: visible ? filePreview.selectionPosition : ""
        padding: shortPanel ? 3 : width < 500 ? 6 : 12
        background: Rectangle {
            radius: previewDialog.shortPanel ? 8 : theme.tokens.radius.window
            color: theme.tokens.colors.window
            border.width: theme.highContrast ? 2 : 1
            border.color: theme.tokens.colors.border
            Rectangle {
                anchors.fill: parent
                anchors.margins: -3
                z: -1
                radius: parent.radius + 3
                color: "transparent"
                border.width: 3
                border.color: "#15000000"
                visible: !previewDialog.shortPanel && !theme.highContrast
            }
        }
        header: Item { implicitHeight: 0 }
        property real zoom: 1
        property int pdfRotation: 0
        property string pdfFitMode: "auto"
        readonly property real renderScale: browser.renderScale
        property bool findOpen: false
        property bool toolsOpen: false
        property bool outlineOpen: false
        property bool pdfPageTextOpen: false
        property var pageDestination: null
        readonly property bool showFind: findOpen && !toolsOpen && !outlineOpen
        readonly property bool showPdfPageText: pdfPageTextOpen && !toolsOpen && !outlineOpen
        // Use the heading's space for Find when the viewport can show only a few lines.
        readonly property bool findReplacesHeading: shortPanel && root.height < 130 && showFind
        readonly property bool textFind: filePreview.kind === "text"
        // Keep the labels for the displayed mode when the preview model is cleared.
        property bool textFindButtonLabel: false
        property bool textFindBarLabels: false
        readonly property bool paged: filePreview.kind === "pdf" || (filePreview.kind === "image" && filePreview.pages > 1)
        readonly property bool fitWidthRequested: pdfFitMode === "width" || (pdfFitMode === "auto" && shortPanel)
        readonly property bool fitPdfWidth: filePreview.kind === "pdf" && fitWidthRequested
        readonly property string pageFormat: filePreview.kind === "pdf" ? "PDF" : "TIFF"
        // Keep the toolbar footprint stable while the current page is rerendered.
        readonly property bool showZoomTools: (filePreview.kind === "image" || filePreview.kind === "pdf")
                                              && !filePreview.passwordRequired
        readonly property bool canFind: textFind ? filePreview.status === "ready"
            : filePreview.kind === "pdf" && filePreview.pages > 0 && !filePreview.passwordRequired
        readonly property var findView: filePreview.findView
        readonly property var outlineView: filePreview.outlineView
        readonly property var pdfPageTextView: filePreview.pdfPageTextView
        readonly property int findScope: filePreview.findScope
        readonly property var match: findOpen && findView.match.page === filePreview.page ? findView.match : null
        onFindScopeChanged: {
            const hadPanelFocus = (findOpen && findBar.activeFocus) || pdfOutline.activeFocus
                || (pdfPageTextOpen && previewText.activeFocus)
            pdfRotation = 0
            pdfFitMode = "auto"
            outlineOpen = false
            pdfPageTextOpen = false
            previewImageScroll.clearPageHistory()
            findOpen = false
            findQuery.text = ""
            if (opened && hadPanelFocus)
                previewPane.forceActiveFocus()
        }
        onFindViewChanged: {
            if (textFind)
                Qt.callLater(previewTextScroll.revealMatch)
            else
                Qt.callLater(previewImageScroll.revealMatch)
        }
        onZoomChanged: if (visible) Qt.callLater(updatePreviewViewport)
        onPdfRotationChanged: if (visible) Qt.callLater(updatePreviewViewport)
        onFitWidthRequestedChanged: if (visible) Qt.callLater(updatePreviewViewport)
        onRenderScaleChanged: if (visible) Qt.callLater(updatePreviewViewport)
        shortPanelLimit: root.width < 400 ? 300 : 240
        shortHeading: (positionLabel ? positionLabel + "   " : "") + (filePreview.name || title)
        showShortHeading: !findReplacesHeading
        regularWidth: Math.max(0, Math.min(840, root.contentItem.width - 24))
        regularHeight: Math.max(0, Math.min(640, root.contentItem.height - 24))
        onShortPanelChanged: {
            if (!shortPanel && toolsOpen)
                setTools(false)
            if (visible)
                Qt.callLater(updatePreviewViewport)
        }
        modal: false
        focus: true
        title: "Quick Preview"
        closePolicy: Popup.CloseOnPressOutside
        standardButtons: Dialog.Close
        footer: DialogButtonBox {
            background: Item {}
            delegate: PreviewButton {}
            padding: previewDialog.shortPanel ? 2 : 10
            PreviewButton {
                id: previewTools
                visible: previewDialog.shortPanel
                text: previewDialog.outlineOpen ? "Back" : previewDialog.toolsOpen ? "Hide tools" : "Tools"
                Accessible.name: previewDialog.outlineOpen ? "Back to PDF preview" : text
                DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
                onClicked: {
                    if (previewDialog.outlineOpen) previewDialog.closeOutline()
                    else previewDialog.setTools(!previewDialog.toolsOpen)
                }
            }
            PreviewButton {
                id: previewOpenWith
                text: qsTr("Open With…")
                enabled: !browser.busy && filePreview.canOpenWith
                DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
                onClicked: filePreview.openWith()
            }
        }
        onRejected: filePreview.close()
        onClosed: {
            toolsOpen = false
            outlineOpen = false
            pdfPageTextOpen = false
            previewImageScroll.clearPageHistory()
            if (filePreview.opened) filePreview.close()
            Qt.callLater(root.focusFiles)
        }
        // Resolve Escape before Qt's asynchronous accessibility key delivery can
        // move it past a pointer press that changes the file and clears Find.
        Shortcut {
            sequence: "Escape"
            enabled: previewDialog.opened && previewDialog.activeFocus
            autoRepeat: false
            onActivated: {
                if (previewDialog.toolsOpen) previewDialog.setTools(false)
                else if (previewDialog.outlineOpen) previewDialog.closeOutline()
                else if (previewDialog.findOpen) previewDialog.closeFind()
                else if (previewDialog.pdfPageTextOpen) previewDialog.closePdfPageText()
                else filePreview.close()
            }
        }
        onOpened: {
            zoom = 1
            pdfRotation = 0
            pdfFitMode = "auto"
            previewPane.forceActiveFocus()
            Qt.callLater(updatePreviewViewport)
            focusContent()
        }
        function setTools(open) {
            toolsOpen = open
            if (open) {
                shortToolsScroll.contentY = shortToolsScroll.originY
                shortToolsScroll.forceActiveFocus()
            } else if (findOpen) {
                findQuery.forceActiveFocus()
            } else {
                previewPane.forceActiveFocus()
                focusContent()
            }
        }
        function navigateFile(event) {
            if (!opened || toolsOpen || outlineOpen || findOpen || pdfPageTextOpen
                    || (event.modifiers & ~Qt.KeypadModifier) !== Qt.NoModifier
                    || (event.key !== Qt.Key_Left && event.key !== Qt.Key_Right))
                return false
            if (!event.isAutoRepeat)
                filePreview.stepFile(event.key === Qt.Key_Right ? 1 : -1)
            event.accepted = true
            return true
        }
        function focusContent() {
            const focused = root.activeFocusItem
            // A disabled navigation button can leave focus on the popup itself.
            if (!opened || !root.active || toolsOpen || outlineOpen || filePreview.busy
                    || (focused !== previewPane && focused !== previewPane.parent))
                return
            if (filePreview.passwordRequired) {
                pdfPassword.forceActiveFocus()
                return
            }
            if (filePreview.status !== "ready") return
            if (previewText.visible)
                previewText.forceActiveFocus()
            else if (previewImage.visible)
                previewImage.forceActiveFocus()
        }
        function openFind() {
            if (!canFind) return
            if (outlineOpen) closeOutline()
            if (pdfPageTextOpen) closePdfPageText()
            toolsOpen = false
            textFindBarLabels = textFind
            findOpen = true
            Qt.callLater(() => {
                if (findOpen) {
                    findQuery.forceActiveFocus(Qt.ShortcutFocusReason)
                    findQuery.selectAll()
                }
            })
        }
        function closeFind() {
            findOpen = false
            findQuery.text = ""
            filePreview.clearFind()
            if (textFind)
                previewText.forceActiveFocus(Qt.OtherFocusReason)
            else
                previewImage.forceActiveFocus(Qt.OtherFocusReason)
        }
        function submitFind() {
            if (textFind)
                filePreview.findPlainText(findQuery.text, previewText.getText(0, previewText.length))
            else
                filePreview.findText(findQuery.text)
        }
        function toggleOutline() {
            if (outlineOpen) {
                closeOutline()
                return
            }
            if (pdfPageTextOpen) closePdfPageText()
            outlineOpen = true
            toolsOpen = false
            pdfOutline.focusCurrentPage()
            pdfOutline.forceActiveFocus(Qt.OtherFocusReason)
            filePreview.loadOutline()
        }
        function closeOutline() {
            outlineOpen = false
            filePreview.cancelOutline()
            if (findOpen)
                findQuery.forceActiveFocus(Qt.OtherFocusReason)
            else {
                previewPane.forceActiveFocus(Qt.OtherFocusReason)
                focusContent()
            }
        }
        function togglePdfPageText() {
            if (pdfPageTextOpen) {
                closePdfPageText()
                return
            }
            if (outlineOpen) closeOutline()
            if (findOpen) closeFind()
            pdfPageTextOpen = true
            toolsOpen = false
            filePreview.loadPdfPageText()
            Qt.callLater(() => {
                if (showPdfPageText) previewText.forceActiveFocus(Qt.OtherFocusReason)
            })
        }
        function closePdfPageText() {
            pdfPageTextOpen = false
            filePreview.clearPdfPageText()
            previewPane.forceActiveFocus(Qt.OtherFocusReason)
            focusContent()
        }
        function changeZoom(value, anchor) {
            const limited = Math.max(0.5, Math.min(8, value))
            if (zoom === limited) return
            zoom = limited
            if (anchor) previewImageScroll.reframe(anchor)
        }
        function fit(mode) {
            pdfFitMode = mode
            changeZoom(1)
        }
        function updatePreviewViewport() {
            previewImageScroll.reframe()
            filePreview.viewport(Math.round(previewViewport.width * renderScale * zoom),
                                 Math.round(previewViewport.height * renderScale * zoom),
                                 fitWidthRequested, pdfRotation % 2 === 1)
        }
        contentItem: GridLayout {
            id: previewPane
            focus: true
            columns: 1
            rowSpacing: previewDialog.findReplacesHeading ? 0 : previewDialog.shortPanel ? 2 : 6
            Keys.onSpacePressed: filePreview.close()
            Keys.onPressed: event => {
                const modifiers = event.modifiers & ~Qt.KeypadModifier
                if (previewDialog.canFind && modifiers === Qt.ControlModifier && event.key === Qt.Key_F) {
                    if (!event.isAutoRepeat)
                        previewDialog.openFind()
                    event.accepted = true
                } else if (!previewDialog.outlineOpen && previewDialog.findOpen && event.key === Qt.Key_F3
                           && (modifiers === Qt.NoModifier || modifiers === Qt.ShiftModifier)) {
                    if (!event.isAutoRepeat)
                        filePreview.stepMatch(modifiers === Qt.ShiftModifier ? -1 : 1)
                    event.accepted = true
                } else if (previewDialog.paged && modifiers === Qt.NoModifier
                        && (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown)) {
                    if (!event.isAutoRepeat)
                        filePreview.stepPage(event.key === Qt.Key_PageDown ? 1 : -1)
                    event.accepted = true
                } else if (filePreview.kind === "image" && event.matches(StandardKey.Copy)) {
                    if (!event.isAutoRepeat) filePreview.copyImage()
                    event.accepted = true
                } else if (previewDialog.showZoomTools && previewZoomOut.enabled) {
                    const control = modifiers === Qt.ControlModifier
                    let targetZoom
                    if (event.matches(StandardKey.ZoomIn) || (control && event.key === Qt.Key_Equal))
                        targetZoom = previewDialog.zoom * 1.5
                    else if (event.matches(StandardKey.ZoomOut) || (control && event.key === Qt.Key_Minus))
                        targetZoom = previewDialog.zoom / 1.5
                    else if (control && event.key === Qt.Key_0) {
                        if (!event.isAutoRepeat) previewDialog.fit("auto")
                        event.accepted = true
                        return
                    }
                    else
                        return
                    if (!event.isAutoRepeat)
                        previewDialog.changeZoom(targetZoom)
                    event.accepted = true
                }
            }
            RowLayout {
                visible: !previewDialog.shortPanel
                Layout.row: 0
                Layout.fillWidth: true
                Layout.preferredHeight: 32
                Layout.minimumHeight: 32
                Layout.maximumHeight: 32
                spacing: 8
                ToolbarGlyph {
                    symbol: "visible"
                    ink: theme.tokens.colors.muted
                    cutout: theme.tokens.colors.window
                }
                Label {
                    Layout.fillWidth: true
                    text: filePreview.name
                    textFormat: Text.PlainText
                    font.pixelSize: theme.tokens.font.body + 2
                    font.weight: Font.DemiBold
                    elide: Text.ElideMiddle
                    color: theme.tokens.colors.text
                    Accessible.name: previewDialog.title + " — " + text
                }
                Label {
                    id: previewPosition
                    Layout.preferredHeight: 24
                    visible: !!text
                    text: previewDialog.positionLabel
                    leftPadding: 10
                    rightPadding: 10
                    verticalAlignment: Text.AlignVCenter
                    color: theme.tokens.colors.muted
                    background: Rectangle {
                        implicitHeight: 24
                        radius: height / 2
                        color: theme.tokens.colors.sidebar
                    }
                }
            }
            GridLayout {
                id: previewToolbar
                parent: previewDialog.shortPanel ? shortToolsBody : previewPane
                readonly property bool stacked: previewDialog.availableWidth < fileNavigation.implicitWidth
                                                  + documentTools.implicitWidth + previewRetry.implicitWidth + 2 * columnSpacing
                readonly property bool pdfActionsOnFirstRow: previewDialog.availableWidth >= fileNavigation.implicitWidth
                    + documentTools.implicitWidth + previewRetry.implicitWidth + pdfActions.implicitWidth + 3 * columnSpacing
                Layout.fillWidth: true
                Layout.row: 1
                Layout.fillHeight: false
                columnSpacing: 6
                rowSpacing: 4
                RowLayout {
                    id: fileNavigation
                    Layout.row: 0
                    Layout.column: 0
                    Layout.minimumHeight: 28
                    Layout.preferredHeight: 28
                    Layout.maximumHeight: 28
                    PreviewButton {
                        id: previewPrevious
                        text: "Previous file"
                        implicitWidth: 34
                        Accessible.name: text
                        ToolTip.text: text
                        ToolTip.delay: 500
                        ToolTip.visible: hovered
                        enabled: previewDialog.opened && filePreview.canPreviewPrevious
                        contentItem: PreviewArrow { symbol: "back" }
                        onClicked: filePreview.stepFile(-1)
                    }
                    PreviewButton {
                        id: previewNext
                        text: "Next file"
                        implicitWidth: 34
                        Accessible.name: text
                        ToolTip.text: text
                        ToolTip.delay: 500
                        ToolTip.visible: hovered
                        enabled: previewDialog.opened && filePreview.canPreviewNext
                        contentItem: PreviewArrow { symbol: "forward" }
                        onClicked: filePreview.stepFile(1)
                    }
                }
                RowLayout {
                    id: documentTools
                    Layout.row: previewToolbar.stacked ? 1 : 0
                    Layout.column: previewToolbar.stacked ? 0 : 1
                    Layout.columnSpan: previewToolbar.stacked ? 2 : 1
                    Layout.fillWidth: true
                    Layout.minimumHeight: 28
                    Layout.preferredHeight: 28
                    Layout.maximumHeight: 28
                    PreviewButton {
                        id: previewPagePrevious
                        implicitWidth: 28
                        visible: previewDialog.paged && !filePreview.passwordRequired
                        text: "‹"
                        Accessible.name: "Previous " + previewDialog.pageFormat + " page"
                        enabled: filePreview.canTurnPage && !browser.busy && filePreview.page > 1
                        onClicked: filePreview.stepPage(-1)
                    }
                    Label {
                        visible: !previewDialog.paged
                        Layout.fillWidth: true
                        Layout.preferredWidth: 96
                        Layout.minimumWidth: 0
                        text: filePreview.details
                        elide: Text.ElideRight
                        color: theme.tokens.colors.muted
                    }
                    TextField {
                        id: previewPageNumber
                        objectName: "previewPageNumber"
                        visible: previewDialog.paged && filePreview.pages > 0
                        readOnly: filePreview.busy || browser.busy || filePreview.pageLabelLookupBusy
                        property int viewRevision: filePreview.viewRevision
                        readonly property bool labelMode: filePreview.hasPageLabels
                        readonly property string pageLabel: filePreview.pageLabel
                        readonly property string labelHelp: "Enter a page label, or # followed by the page number."
                        property string errorText: ""
                        Layout.preferredWidth: 58
                        Layout.minimumWidth: 44
                        Layout.fillHeight: true
                        horizontalAlignment: TextInput.AlignHCenter
                        selectByMouse: true
                        inputMethodHints: labelMode ? Qt.ImhNoPredictiveText : Qt.ImhDigitsOnly
                        Accessible.name: previewDialog.pageFormat + " page number"
                        Accessible.description: errorText || "Page " + filePreview.page + " of " + filePreview.pages + ". "
                            + (labelMode ? (pageLabel ? "Page label " + pageLabel + ". " : "") + labelHelp : "Press Enter to go to a page.")
                        ToolTip.visible: labelMode && hovered
                        ToolTip.text: labelHelp
                        function resetPage() {
                            if (labelMode && pageLabel)
                                text = pageLabel.startsWith("#") ? "#" + pageLabel : pageLabel
                            else
                                text = (labelMode ? "#" : "") + filePreview.page
                            errorText = ""
                        }
                        function finishPageJump() {
                            resetPage()
                            if (previewDialog.toolsOpen)
                                previewDialog.setTools(false)
                            if (previewDialog.showPdfPageText)
                                previewText.forceActiveFocus(Qt.OtherFocusReason)
                            else
                                previewImage.forceActiveFocus(Qt.OtherFocusReason)
                        }
                        function showPageError(message) {
                            errorText = message
                            Accessible.announce(message, Accessible.Polite)
                        }
                        Component.onCompleted: resetPage()
                        onViewRevisionChanged: resetPage()
                        onLabelModeChanged: if (!activeFocus) resetPage()
                        onPageLabelChanged: if (!activeFocus) resetPage()
                        onActiveFocusChanged: if (!activeFocus && !filePreview.pageLabelLookupBusy) resetPage()
                        onTextEdited: errorText = ""
                        onAccepted: {
                            if (readOnly)
                                return
                            const value = text.trim()
                            if (labelMode && (!value.startsWith("#") || value.startsWith("##"))) {
                                if (!filePreview.lookupPageLabel(value.startsWith("##") ? value.slice(1) : value))
                                    showPageError(labelHelp)
                                return
                            }
                            const number = labelMode ? value.slice(1) : value
                            const page = Number(number)
                            if (!/^[0-9]+$/.test(number) || page < 1 || page > filePreview.pages) {
                                showPageError(labelMode ? "Enter a page number from #1 to #" + filePreview.pages + "."
                                                        : "Enter a page from 1 to " + filePreview.pages + ".")
                                return
                            }
                            if (filePreview.goToPage(page))
                                finishPageJump()
                        }
                        Connections {
                            target: filePreview
                            function onPageLabelLookupFinished(success, message) {
                                if (!success)
                                    previewPageNumber.showPageError(message)
                                else if (root.active && previewDialog.activeFocus)
                                    previewPageNumber.finishPageJump()
                                else
                                    previewPageNumber.resetPage()
                            }
                        }
                    }
                    Label {
                        visible: previewPageNumber.visible
                        text: previewPageNumber.labelMode ? "(" + filePreview.page + "/" + filePreview.pages + ")" : "of " + filePreview.pages
                        color: theme.tokens.colors.muted
                    }
                    PreviewButton {
                        id: previewPageNext
                        implicitWidth: 28
                        visible: previewPagePrevious.visible
                        text: "›"
                        Accessible.name: "Next " + previewDialog.pageFormat + " page"
                        enabled: filePreview.canTurnPage && !browser.busy && filePreview.page < filePreview.pages
                        onClicked: filePreview.stepPage(1)
                    }
                    PreviewButton { id: previewZoomOut; visible: previewDialog.showZoomTools; enabled: filePreview.canZoom; text: "−"; Accessible.name: "Zoom out"; implicitWidth: 28; onClicked: previewDialog.changeZoom(previewDialog.zoom / 1.5) }
                    PreviewButton { id: previewZoomIn; visible: previewZoomOut.visible; enabled: previewZoomOut.enabled; text: "+"; Accessible.name: "Zoom in"; implicitWidth: 28; onClicked: previewDialog.changeZoom(previewDialog.zoom * 1.5) }
                    PreviewButton {
                        id: previewFit
                        visible: previewZoomOut.visible
                        enabled: previewZoomOut.enabled
                        text: "Fit"
                        Accessible.name: previewDialog.shortPanel && filePreview.kind === "pdf" ? "Fit PDF width" : text
                        ToolTip.visible: hovered && filePreview.kind === "pdf"
                        ToolTip.text: "Automatic fit"
                        implicitWidth: 36
                        onClicked: previewDialog.fit("auto")
                    }
                    PreviewButton {
                        id: previewRotate
                        visible: filePreview.kind === "pdf" && previewDialog.showZoomTools
                        enabled: filePreview.canZoom
                        implicitWidth: 30
                        text: "↻"
                        Accessible.name: "Rotate PDF clockwise"
                        ToolTip.visible: hovered
                        ToolTip.text: Accessible.name
                        onClicked: previewDialog.pdfRotation = (previewDialog.pdfRotation + 1) % 4
                    }
                    Item { Layout.fillWidth: true; visible: previewDialog.paged }
                }
                RowLayout {
                    id: pdfActions
                    Layout.row: previewToolbar.pdfActionsOnFirstRow ? 0 : (previewToolbar.stacked ? 2 : 1)
                    Layout.column: previewToolbar.pdfActionsOnFirstRow ? 2 : 0
                    Layout.columnSpan: previewToolbar.pdfActionsOnFirstRow ? 1 : (previewToolbar.stacked ? 2 : 3)
                    Layout.alignment: Qt.AlignLeft | Qt.AlignVCenter
                    visible: filePreview.kind === "pdf" && previewDialog.showZoomTools
                    PreviewButton {
                        id: previewPdfFit
                        enabled: filePreview.canZoom
                        implicitWidth: 84
                        text: previewDialog.fitPdfWidth ? "Fit Page" : "Fit Width"
                        onClicked: previewDialog.fit(previewDialog.fitPdfWidth ? "page" : "width")
                    }
                    PreviewButton {
                        id: previewContents
                        enabled: previewDialog.outlineOpen || (filePreview.pages > 0 && filePreview.status === "ready")
                        text: "Contents"
                        checkable: true
                        checked: previewDialog.outlineOpen
                        onClicked: previewDialog.toggleOutline()
                    }
                    PreviewButton {
                        id: previewPdfBack
                        implicitWidth: 28
                        text: "←"
                        Accessible.name: "Previous PDF reading position"
                        ToolTip.visible: hovered
                        ToolTip.text: Accessible.name
                        enabled: previewImageScroll.historyReady && previewImageScroll.pageBack.length > 0
                        onClicked: previewImageScroll.moveHistory(true)
                    }
                    PreviewButton {
                        id: previewPdfForward
                        implicitWidth: 28
                        text: "→"
                        Accessible.name: "Next PDF reading position"
                        ToolTip.visible: hovered
                        ToolTip.text: Accessible.name
                        enabled: previewImageScroll.historyReady && previewImageScroll.pageForward.length > 0
                        onClicked: previewImageScroll.moveHistory(false)
                    }
                }
                PreviewButton {
                    id: previewRetry
                    Layout.row: 0
                    Layout.column: previewToolbar.stacked ? 1 : (pdfActions.visible && previewToolbar.pdfActionsOnFirstRow ? 3 : 2)
                    Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
                    text: "Retry"
                    enabled: !filePreview.busy
                    onClicked: filePreview.retry()
                }
            }
            StackLayout {
                parent: previewDialog.shortPanel && !previewDialog.showFind ? shortToolsBody : previewPane
                Layout.row: 2
                Layout.fillWidth: true
                Layout.preferredHeight: previewDialog.findReplacesHeading ? 24 : 32
                Layout.minimumHeight: Layout.preferredHeight
                Layout.maximumHeight: Layout.preferredHeight
                currentIndex: previewDialog.showFind ? 1 : 0
                RowLayout {
                    Layout.fillWidth: true
                    Label {
                        id: previewStatus
                        readonly property bool hasCopyResult: visible && text.length > 0 && text === filePreview.copyNotice
                        Layout.fillWidth: true
                        Layout.preferredHeight: 32
                        Layout.minimumHeight: 32
                        Layout.maximumHeight: 32
                        leftPadding: 4
                        rightPadding: 4
                        maximumLineCount: 2
                        elide: Text.ElideRight
                        text: previewPageNumber.errorText || (previewDialog.pdfPageTextOpen && previewDialog.pdfPageTextView.limited
                            ? previewDialog.pdfPageTextView.message : "") || (previewDialog.pdfPageTextOpen && previewDialog.pdfPageTextView.recognized
                            ? "Recognized text" : "") || (filePreview.pageLabelLookupBusy ? "Looking up page label…"
                            : filePreview.busy ? "Loading preview…" : filePreview.message)
                        textFormat: Text.PlainText
                        wrapMode: Text.WordWrap
                        color: previewPageNumber.errorText ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
                        Accessible.name: text
                        Accessible.focusable: hasCopyResult
                        onHasCopyResultChanged: {
                            // Qt only removes a tab stop after it has lost focus.
                            if (!hasCopyResult && activeFocus) {
                                previewPane.forceActiveFocus(Qt.OtherFocusReason)
                                previewDialog.focusContent()
                            }
                            activeFocusOnTab = hasCopyResult
                        }
                        background: Rectangle {
                            visible: previewStatus.activeFocus && previewStatus.hasCopyResult && root.active
                            color: "transparent"
                            border.width: 2
                            border.color: theme.tokens.colors.focus
                        }
                    }
                    PreviewButton {
                        id: previewAnimation
                        visible: filePreview.canPlayAnimation
                        enabled: !browser.busy
                        text: filePreview.animationLoading ? "Cancel" : filePreview.animationPlaying ? "Pause" : "Play"
                        Accessible.name: text + " animation"
                        onClicked: filePreview.toggleAnimation()
                    }
                    PreviewButton { id: previewCopyImage; text: "Copy Image"; visible: filePreview.kind === "image"; enabled: filePreview.canCopyImage && !browser.busy; onClicked: filePreview.copyImage() }
                    CheckBox {
                        id: previewWrap
                        text: "Wrap text"
                        checked: true
                        visible: previewDialog.textFind
                        onToggled: if (checked)
                            previewTextScroll.contentItem.contentX = previewTextScroll.contentItem.originX
                    }
                    PreviewButton {
                        id: previewPdfPageText
                        text: "Page Text"
                        visible: filePreview.kind === "pdf" && !filePreview.passwordRequired
                        enabled: previewDialog.pdfPageTextOpen || filePreview.status === "ready"
                        checkable: true
                        checked: previewDialog.pdfPageTextOpen
                        onClicked: previewDialog.togglePdfPageText()
                    }
                    PreviewButton {
                        id: previewPdfCopyText
                        text: "Copy Text"
                        visible: previewDialog.pdfPageTextOpen && !previewDialog.pdfPageTextView.canRecognize
                        enabled: previewText.length > 0
                        focusPolicy: Qt.TabFocus
                        onClicked: {
                            const fullPage = !previewText.selectedText.length
                            if (fullPage) previewText.selectAll()
                            previewText.copy()
                            if (fullPage) previewText.deselect()
                        }
                    }
                    PreviewButton {
                        id: previewPdfRecognize
                        text: previewDialog.pdfPageTextView.recognizing ? "Recognizing…" : "Recognize Text"
                        visible: previewDialog.pdfPageTextOpen && previewDialog.pdfPageTextView.canRecognize
                        enabled: !previewDialog.pdfPageTextView.busy && filePreview.status === "ready"
                        onClicked: {
                            filePreview.recognizePdfPageText(previewDialog.pdfRotation * 90)
                            if (previewDialog.toolsOpen)
                                previewDialog.setTools(false)
                            previewText.forceActiveFocus(Qt.OtherFocusReason)
                        }
                    }
                    PreviewButton {
                        id: previewFind
                        text: "Find"
                        Accessible.name: previewDialog.textFindButtonLabel ? "Find in text" : "Find in PDF"
                        visible: previewDialog.canFind && !previewDialog.findOpen
                        onClicked: previewDialog.openFind()
                    }
                }
                FocusScope {
                    id: findBar
                    implicitHeight: findControls.implicitHeight
                    RowLayout {
                        id: findControls
                        width: parent.width
                        anchors.verticalCenter: parent.verticalCenter
                        TextField {
                            id: findQuery
                            Layout.fillWidth: true
                            placeholderText: previewDialog.textFindBarLabels ? "Find in text" : "Find in PDF"
                            Accessible.name: previewDialog.textFindBarLabels ? "Text search" : "PDF search text"
                            Accessible.description: "Press Enter to search or go to the next match."
                            maximumLength: 256
                            selectByMouse: true
                            onTextChanged: if (previewDialog.findOpen) filePreview.clearFind()
                            onAccepted: previewDialog.submitFind()
                        }
                        Label {
                            id: findStatus
                            Layout.maximumWidth: findBar.width * 0.34
                            elide: Text.ElideRight
                            visible: previewDialog.findOpen && text !== ""
                            color: theme.tokens.colors.muted
                            text: {
                                const view = previewDialog.findView
                                if (view.busy) return "Searching PDF…"
                                if (view.error) return view.error
                                if (!view.searched) return ""
                                if (!view.count) return view.limited ? "No matches within the search limit." : "No matches."
                                return view.index + " of " + view.count + (view.limited ? " matches found within the search limit" : " matches")
                            }
                            onTextChanged: findNotice.replaceResult()
                        }
                        PreviewButton {
                            id: findPrevious
                            text: "‹"
                            Accessible.name: previewDialog.textFindBarLabels ? "Previous text match" : "Previous PDF match"
                            implicitWidth: 28
                            enabled: previewDialog.findView.count > 0 && !browser.busy
                            onClicked: filePreview.stepMatch(-1)
                        }
                        PreviewButton {
                            id: findNext
                            text: "›"
                            Accessible.name: previewDialog.textFindBarLabels ? "Next text match" : "Next PDF match"
                            implicitWidth: 28
                            enabled: findQuery.text.trim() !== "" && !previewDialog.findView.busy
                                && !browser.busy
                            onClicked: previewDialog.submitFind()
                        }
                        PreviewButton {
                            text: "×"
                            Accessible.name: previewDialog.textFindBarLabels ? "Close text search" : "Close PDF search"
                            implicitWidth: 28
                            onClicked: previewDialog.closeFind()
                        }
                    }
                    Item {
                        id: findNotice
                        anchors.fill: parent
                        readonly property bool canAnnounce: root.active && previewDialog.opened && previewDialog.findOpen
                        property string legacyText: ""
                        visible: canAnnounce && legacyText.length > 0
                        Accessible.role: Accessible.Notification
                        Accessible.name: legacyText
                        Accessible.focusable: false

                        function clear() {
                            findAnnouncement.stop()
                            legacyText = ""
                        }
                        function replaceResult() {
                            clear()
                            if (!canAnnounce || !findStatus.text || previewDialog.findView.busy)
                                return
                            // Let legacy readers finish echoing the query before showing a notification.
                            findAnnouncement.interval = browser.has_announcement_listener() ? 350 : 1200
                            findAnnouncement.start()
                        }
                        onCanAnnounceChanged: if (!canAnnounce) clear()

                        Timer {
                            id: findAnnouncement
                            onTriggered: {
                                if (!findNotice.canAnnounce || !findStatus.text || previewDialog.findView.busy)
                                    return
                                if (browser.has_announcement_listener())
                                    findStatus.Accessible.announce(findStatus.text, Accessible.Polite)
                                else
                                    findNotice.legacyText = findStatus.text
                            }
                        }
                    }
                }
            }
            Item {
                id: previewViewport
                Layout.row: 3
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 0
                clip: true
                onWidthChanged: if (previewDialog.visible) Qt.callLater(previewDialog.updatePreviewViewport)
                onHeightChanged: if (previewDialog.visible) Qt.callLater(previewDialog.updatePreviewViewport)
                Item {
                    id: copyNotice
                    anchors.fill: parent
                    readonly property bool canAnnounce: root.active && previewDialog.opened
                    readonly property string result: filePreview.copyNotice
                    property string legacyText: ""
                    property int addressEdits: 0
                    property bool waitingForInput: false
                    visible: canAnnounce && legacyText.length > 0
                    Accessible.role: Accessible.Notification
                    Accessible.name: legacyText
                    Accessible.focusable: false

                    function clear() {
                        copyAnnouncement.stop()
                        waitingForInput = false
                        legacyText = ""
                    }
                    function publish() {
                        if (!canAnnounce || !result.length)
                            return
                        if (browser.has_announcement_listener())
                            previewStatus.Accessible.announce(result, Accessible.Polite)
                        else if (addressEdits >= 24 && copyAddressQuiet.running)
                            waitingForInput = true
                        else
                            legacyText = result
                    }
                    onCanAnnounceChanged: if (!canAnnounce) clear()
                    onResultChanged: {
                        clear()
                        if (canAnnounce && result.length > 0) {
                            copyAnnouncement.interval = browser.has_announcement_listener() ? 350 : 1200
                            copyAnnouncement.start()
                        }
                    }
                    Timer {
                        id: copyAnnouncement
                        onTriggered: copyNotice.publish()
                    }
                    Connections {
                        target: address
                        function onTextEdited() {
                            copyNotice.addressEdits += 1
                            copyAddressQuiet.restart()
                        }
                    }
                    Timer {
                        id: copyAddressQuiet
                        // A burst of address edits can leave key echo queued in legacy readers.
                        interval: 6000
                        onTriggered: {
                            copyNotice.addressEdits = 0
                            if (copyNotice.waitingForInput) {
                                copyNotice.waitingForInput = false
                                copyNotice.publish()
                            }
                        }
                    }
                }
                RowLayout {
                    id: passwordPrompt
                    anchors.centerIn: parent
                    width: Math.max(0, Math.min(parent.width - 16, 360))
                    visible: filePreview.passwordRequired
                    onVisibleChanged: if (visible) Qt.callLater(() => {
                        if (visible && previewDialog.opened && !previewDialog.toolsOpen && !filePreview.busy)
                            pdfPassword.forceActiveFocus()
                    })
                    enabled: !previewDialog.toolsOpen && !previewDialog.outlineOpen
                    function submit() {
                        if (filePreview.busy || !pdfPassword.length) return
                        const accepted = filePreview.unlockPdf(pdfPassword.text)
                        pdfPassword.clear()
                        if (accepted) previewPane.forceActiveFocus()
                    }
                    Item {
                        Layout.fillWidth: true
                        implicitHeight: pdfPassword.implicitHeight
                        implicitWidth: pdfPassword.implicitWidth
                        TextField {
                            id: pdfPassword
                            anchors.fill: parent
                            placeholderText: previewDialog.shortPanel && filePreview.message ? filePreview.message : "PDF password"
                            // Qt text events can carry the raw edit. Expose only the sibling's mask to AT-SPI.
                            Accessible.ignored: true
                            Accessible.role: Accessible.Pane
                            echoMode: TextInput.Password
                            passwordMaskDelay: 0
                            inputMethodHints: Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText
                            maximumLength: 256
                            readOnly: filePreview.busy || browser.busy
                            onVisibleChanged: if (!visible) clear()
                            onAccepted: passwordPrompt.submit()
                        }
                        Item {
                            anchors.fill: parent
                            readonly property string text: "•".repeat(pdfPassword.length)
                            Accessible.role: Accessible.EditableText
                            Accessible.name: "PDF password"
                            Accessible.labelledBy: previewStatus
                            Accessible.description: filePreview.message ? "PDF password. " + filePreview.message : ""
                            Accessible.passwordEdit: true
                            Accessible.focused: pdfPassword.activeFocus
                            Accessible.onPressAction: pdfPassword.forceActiveFocus()
                            onActiveFocusChanged: if (activeFocus) pdfPassword.forceActiveFocus()
                        }
                    }
                    PreviewButton {
                        text: "Unlock"
                        enabled: !pdfPassword.readOnly && pdfPassword.length > 0
                        onClicked: passwordPrompt.submit()
                    }
                }
                Flickable {
                    id: previewImageScroll
                    property var viewMetrics: null
                    property int revealedMatch: -1
                    property var pageBack: []
                    property var pageForward: []
                    readonly property bool historyReady: previewDialog.opened && filePreview.kind === "pdf"
                        && filePreview.status === "ready" && previewImage.status === Image.Ready && !browser.busy
                        && !previewDialog.pageDestination && previewImage.paintedWidth > 0 && previewImage.paintedHeight > 0
                        && viewMetrics !== null && viewMetrics.revision === filePreview.viewRevision
                    readonly property bool pointerPannable: enabled && visible && root.active && previewDialog.opened
                        && filePreview.status === "ready" && previewImage.status === Image.Ready
                        && viewMetrics !== null && viewMetrics.revision === filePreview.viewRevision
                        && (contentWidth > width || contentHeight > height)
                    width: viewMetrics ? viewMetrics.width : 0
                    height: viewMetrics ? viewMetrics.height : 0
                    visible: !previewDialog.showPdfPageText && !filePreview.passwordRequired
                        && (filePreview.kind === "image" || filePreview.kind === "pdf")
                    enabled: !previewDialog.toolsOpen && !previewDialog.outlineOpen
                    onVisibleChanged: if (visible) {
                        Qt.callLater(reframe)
                        Qt.callLater(revealPageDestination)
                    }
                    clip: true
                    acceptedButtons: Qt.NoButton
                    contentWidth: viewMetrics ? viewMetrics.contentWidth : 0
                    contentHeight: viewMetrics ? viewMetrics.contentHeight : 0
                    function positionWithinBounds(x, y) {
                        contentX = originX + Math.max(0, Math.min(contentWidth - width, x))
                        contentY = originY + Math.max(0, Math.min(contentHeight - height, y))
                    }
                    function pan(dx, dy) {
                        cancelFlick()
                        positionWithinBounds(contentX - originX + dx, contentY - originY + dy)
                    }
                    function pagePoint(x, y) {
                        return previewImage.mapToItem(contentItem,
                            (previewImage.width - previewImage.paintedWidth) / 2 + x * previewImage.paintedWidth,
                            (previewImage.height - previewImage.paintedHeight) / 2 + y * previewImage.paintedHeight)
                    }
                    function clearPageHistory() {
                        pageBack = []
                        pageForward = []
                        previewDialog.pageDestination = null
                    }
                    function currentReadingPosition() {
                        const center = previewImage.mapFromItem(contentItem,
                            contentX - originX + width / 2, contentY - originY + height / 2)
                        const left = (previewImage.width - previewImage.paintedWidth) / 2
                        const top = (previewImage.height - previewImage.paintedHeight) / 2
                        return {page: filePreview.page, center: {
                            x: Math.max(0, Math.min(1, (center.x - left) / previewImage.paintedWidth)),
                            y: Math.max(0, Math.min(1, (center.y - top) / previewImage.paintedHeight))
                        }}
                    }
                    function remember(history, location) {
                        // Keep at most 64 positions in either direction.
                        return history.slice(-63).concat([location])
                    }
                    function followDestination(entry) {
                        const position = entry.position
                        const positioned = position && Object.keys(position).length > 0
                        const source = historyReady && (positioned || entry.page !== filePreview.page)
                            ? currentReadingPosition() : null
                        if (!filePreview.goToPage(entry.page)) return false
                        if (source) {
                            pageBack = remember(pageBack, source)
                            pageForward = []
                        }
                        previewDialog.pageDestination = positioned ? {position, revision: filePreview.viewRevision} : null
                        Qt.callLater(revealPageDestination)
                        return true
                    }
                    function moveHistory(back) {
                        const history = back ? pageBack : pageForward
                        if (!historyReady || !history.length) return
                        const target = history[history.length - 1]
                        const source = currentReadingPosition()
                        if (!filePreview.goToPage(target.page)) return
                        if (back) {
                            pageBack = history.slice(0, -1)
                            pageForward = remember(pageForward, source)
                        } else {
                            pageForward = history.slice(0, -1)
                            pageBack = remember(pageBack, source)
                        }
                        previewDialog.pageDestination = {center: target.center, revision: filePreview.viewRevision}
                        if (previewDialog.outlineOpen)
                            previewDialog.closeOutline()
                        else if (previewDialog.toolsOpen)
                            previewDialog.setTools(false)
                        else {
                            previewPane.forceActiveFocus(Qt.OtherFocusReason)
                            previewDialog.focusContent()
                        }
                        Qt.callLater(revealPageDestination)
                    }
                    function revealPageDestination() {
                        const destination = previewDialog.pageDestination
                        if (!destination) return
                        if (destination.revision !== filePreview.viewRevision || filePreview.status === "error") {
                            previewDialog.pageDestination = null
                            return
                        }
                        if (filePreview.status !== "ready" || previewImage.status !== Image.Ready) return
                        reframe()
                        if (!viewMetrics || viewMetrics.revision !== destination.revision) return
                        previewDialog.pageDestination = null
                        if (destination.center) {
                            const center = pagePoint(destination.center.x, destination.center.y)
                            cancelFlick()
                            positionWithinBounds(center.x - width / 2, center.y - height / 2)
                            return
                        }
                        const position = filePreview.destinationPosition(destination.position)
                        const hasX = position.x !== undefined
                        const hasY = position.y !== undefined
                        const point = pagePoint(hasX ? position.x : 0.5, hasY ? position.y : 0.5)
                        const opposite = position.oppositeX === undefined ? point : pagePoint(position.oppositeX, position.oppositeY)
                        const x = viewMetrics.sideways ? hasY : hasX
                        const y = viewMetrics.sideways ? hasX : hasY
                        cancelFlick()
                        positionWithinBounds(x ? Math.min(point.x, opposite.x) : contentX - originX,
                                             y ? Math.min(point.y, opposite.y) : contentY - originY)
                    }
                    function revealMatch() {
                        const match = previewDialog.match
                        const revision = previewDialog.findView.revision
                        if (!match || revealedMatch === revision || filePreview.status !== "ready"
                                || previewImage.status !== Image.Ready)
                            return
                        reframe()
                        if (!viewMetrics || viewMetrics.revision !== filePreview.viewRevision)
                            return
                        const box = match.boxes[0]
                        const target = pagePoint(box.x + box.width / 2, box.y + box.height / 2)
                        cancelFlick()
                        positionWithinBounds(target.x - width / 2, target.y - height / 2)
                        revealedMatch = revision
                    }
                    function reframe(anchor) {
                        if (!visible || previewViewport.width <= 0 || previewViewport.height <= 0)
                            return
                        const old = viewMetrics
                        const revision = filePreview.viewRevision
                        const sameView = old && old.revision === revision
                        // Keep usable geometry while the renderer is replacing the image.
                        let sourceAspect
                        if (previewImage.status === Image.Ready && filePreview.status === "ready")
                            sourceAspect = previewImage.sourceSize.width / previewImage.sourceSize.height
                        else if (sameView)
                            sourceAspect = old.sourceAspect
                        else
                            return
                        const w = previewViewport.width
                        const h = previewViewport.height
                        const zoom = previewDialog.zoom
                        const fitWidth = previewDialog.fitPdfWidth
                        const turn = previewDialog.pdfRotation
                        const sideways = turn % 2 === 1
                        const aspect = sideways ? 1 / sourceAspect : sourceAspect
                        if (sameView && old.width === w && old.height === h && old.sourceAspect === sourceAspect
                                && old.zoom === zoom && old.fitWidth === fitWidth && old.turn === turn)
                            return
                        const x = anchor ? anchor.x : w / 2
                        const y = anchor ? anchor.y : h / 2
                        let imageX = 0.5
                        let imageY = previewDialog.paged ? 0 : 0.5
                        if (sameView) {
                            const oldLeft = (old.contentWidth - old.imageWidth) / 2
                            const oldTop = (old.contentHeight - old.imageHeight) / 2
                            imageX = (contentX - originX + (anchor ? x : old.width / 2) - oldLeft) / old.imageWidth
                            imageY = (contentY - originY + (anchor ? y : old.height / 2) - oldTop) / old.imageHeight
                            if (anchor) {
                                imageX = Math.max(0, Math.min(1, imageX))
                                imageY = Math.max(0, Math.min(1, imageY))
                            }
                            // Rotate the normalized reading point along with the rendered page.
                            const fromX = imageX
                            switch ((turn - old.turn + 4) % 4) {
                            case 1: imageX = 1 - imageY; imageY = fromX; break
                            case 2: imageX = 1 - imageX; imageY = 1 - imageY; break
                            case 3: imageX = imageY; imageY = 1 - fromX; break
                            }
                        }
                        const imageWidth = (fitWidth ? w : Math.min(w, h * aspect)) * zoom
                        const imageHeight = imageWidth / aspect
                        const nextWidth = Math.max(w, imageWidth)
                        const nextHeight = Math.max(h, imageHeight)
                        cancelFlick()
                        viewMetrics = {width: w, height: h, contentWidth: nextWidth, contentHeight: nextHeight,
                                       imageWidth, imageHeight, sourceAspect, turn, sideways, zoom, fitWidth, revision}
                        positionWithinBounds(imageX * imageWidth + (nextWidth - imageWidth) / 2 - x,
                                             imageY * imageHeight + (nextHeight - imageHeight) / 2 - y)
                    }
                    WheelHandler {
                        id: previewWheelZoom
                        parent: previewImageScroll
                        target: null
                        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                        acceptedModifiers: Qt.ControlModifier
                        enabled: previewImageScroll.enabled && previewDialog.opened && filePreview.canZoom
                        onWheel: event => {
                            const delta = event.angleDelta.y || event.pixelDelta.y
                            if (!delta) {
                                event.accepted = false
                                return
                            }
                            // A Flickable can deliver the handler's position in scrolled content coordinates.
                            const anchor = previewImageScroll.mapFromItem(null, previewWheelZoom.point.scenePosition)
                            previewDialog.changeZoom(previewDialog.zoom * Math.pow(1.5, delta / 120), anchor)
                        }
                    }
                    MouseArea {
                        id: previewPointerPan
                        property bool panning: false
                        property bool dragged: false
                        property point lastPosition
                        property point pressPosition
                        property var pressedLink: null
                        property bool pointingAtLink: containsMouse && linkAt(mouseX, mouseY) !== null
                        parent: previewImageScroll
                        anchors.fill: parent
                        enabled: previewImageScroll.pointerPannable || pdfPageLinks.count > 0
                        acceptedButtons: Qt.LeftButton
                        preventStealing: true
                        hoverEnabled: true
                        cursorShape: dragged && panning ? Qt.ClosedHandCursor
                            : pointingAtLink ? Qt.PointingHandCursor
                            : previewImageScroll.pointerPannable ? Qt.OpenHandCursor : Qt.ArrowCursor
                        function linkAt(x, y) {
                            for (let index = pdfPageLinks.count - 1; index >= 0; --index) {
                                const link = pdfPageLinks.itemAt(index)
                                if (link && link.contains(mapToItem(link, x, y))) return link
                            }
                            return null
                        }
                        function resetPointer() {
                            pressedLink = null
                            panning = false
                            dragged = false
                        }
                        onPressed: mouse => {
                            const link = linkAt(mouse.x, mouse.y)
                            const canPan = previewImageScroll.pointerPannable && mouse.source === Qt.MouseEventNotSynthesized
                            if (mouse.modifiers !== Qt.NoModifier || (!link && !canPan)) {
                                mouse.accepted = false
                                return
                            }
                            pressedLink = link
                            pressPosition = lastPosition = Qt.point(mouse.x, mouse.y)
                            panning = canPan
                            previewImageScroll.cancelFlick()
                            previewImage.forceActiveFocus(Qt.MouseFocusReason)
                        }
                        onPositionChanged: mouse => {
                            if ((pressedLink || panning) && !dragged
                                    && Math.hypot(mouse.x - pressPosition.x, mouse.y - pressPosition.y)
                                       >= Qt.styleHints.startDragDistance)
                                dragged = true
                            if (!panning) return
                            previewImageScroll.pan(lastPosition.x - mouse.x, lastPosition.y - mouse.y)
                            lastPosition = Qt.point(mouse.x, mouse.y)
                        }
                        onReleased: mouse => {
                            const link = pressedLink
                            const activate = link && !dragged && link === linkAt(mouse.x, mouse.y)
                            resetPointer()
                            if (activate) link.activate()
                        }
                        onCanceled: resetPointer()
                        onEnabledChanged: if (!enabled) resetPointer()
                    }
                    Image {
                        id: previewImage
                        readonly property var metrics: previewImageScroll.viewMetrics
                        x: (previewImageScroll.contentWidth - width) / 2
                        y: (previewImageScroll.contentHeight - height) / 2
                        width: metrics ? (metrics.sideways ? metrics.imageHeight : metrics.imageWidth) : 0
                        height: metrics ? (metrics.sideways ? metrics.imageWidth : metrics.imageHeight) : 0
                        rotation: metrics ? metrics.turn * 90 : 0
                        source: filePreview.imageUrl
                        onSourceChanged: Qt.callLater(previewImageScroll.reframe)
                        onStatusChanged: {
                            Qt.callLater(previewImageScroll.reframe)
                            Qt.callLater(previewImageScroll.revealMatch)
                            Qt.callLater(previewImageScroll.revealPageDestination)
                        }
                        onSourceSizeChanged: Qt.callLater(previewImageScroll.reframe)
                        cache: false
                        fillMode: Image.PreserveAspectFit
                        smooth: true
                        activeFocusOnTab: true
                        Accessible.role: Accessible.Graphic
                        Accessible.focusable: true
                        Accessible.name: previewDialog.paged
                            ? filePreview.name + ", page " + filePreview.page + " of " + filePreview.pages
                            : filePreview.name
                        Repeater {
                            model: previewDialog.match && previewImage.status === Image.Ready
                                && filePreview.status === "ready" ? previewDialog.match.boxes : []
                            Rectangle {
                                required property var modelData
                                x: (previewImage.width - previewImage.paintedWidth) / 2 + modelData.x * previewImage.paintedWidth
                                y: (previewImage.height - previewImage.paintedHeight) / 2 + modelData.y * previewImage.paintedHeight
                                width: modelData.width * previewImage.paintedWidth
                                height: modelData.height * previewImage.paintedHeight
                                color: "#ffd34e"
                                opacity: 0.46
                                Accessible.ignored: true
                            }
                        }
                        Repeater {
                            id: pdfPageLinks
                            model: previewImageScroll.enabled && previewImage.status === Image.Ready
                                && filePreview.status === "ready" ? filePreview.pageLinks : []
                            Rectangle {
                                id: pdfPageLink
                                required property var modelData
                                x: (previewImage.width - previewImage.paintedWidth) / 2 + modelData.x * previewImage.paintedWidth
                                y: (previewImage.height - previewImage.paintedHeight) / 2 + modelData.y * previewImage.paintedHeight
                                width: modelData.width * previewImage.paintedWidth
                                height: modelData.height * previewImage.paintedHeight
                                color: "transparent"
                                border.width: activeFocus ? 2 : 0
                                border.color: theme.tokens.colors.focus
                                activeFocusOnTab: true
                                Accessible.role: Accessible.Link
                                Accessible.name: "Go to PDF page " + modelData.page
                                Accessible.focusable: true
                                Accessible.onPressAction: activate()
                                function activate() {
                                    previewImage.forceActiveFocus(Qt.OtherFocusReason)
                                    previewImageScroll.followDestination(modelData)
                                }
                                onActiveFocusChanged: {
                                    if (!activeFocus) return
                                    const center = mapToItem(previewImageScroll, width / 2, height / 2)
                                    if (center.x < 0 || center.x > previewImageScroll.width
                                            || center.y < 0 || center.y > previewImageScroll.height) {
                                        previewImageScroll.pan(center.x - previewImageScroll.width / 2,
                                                               center.y - previewImageScroll.height / 2)
                                    }
                                }
                                Keys.onReturnPressed: event => { if (!event.isAutoRepeat) activate() }
                                Keys.onEnterPressed: event => { if (!event.isAutoRepeat) activate() }
                                Keys.onSpacePressed: event => { if (!event.isAutoRepeat) activate() }
                            }
                        }
                        Keys.onPressed: event => {
                            if (event.modifiers !== Qt.NoModifier && event.modifiers !== Qt.KeypadModifier)
                                return
                            switch (event.key) {
                            case Qt.Key_Left:
                            case Qt.Key_Right:
                                if (filePreview.status === "ready" && !previewImageScroll.pointerPannable
                                        && previewDialog.navigateFile(event))
                                    return
                                previewImageScroll.pan(event.key === Qt.Key_Left ? -40 : 40, 0)
                                break
                            case Qt.Key_Up: previewImageScroll.pan(0, -40); break
                            case Qt.Key_Down: previewImageScroll.pan(0, 40); break
                            default: return
                            }
                            event.accepted = true
                        }
                    }
                    ScrollBar.vertical: ScrollBar {}
                    ScrollBar.horizontal: ScrollBar {}
                }
                ScrollView {
                    id: previewTextScroll
                    anchors.fill: parent
                    visible: filePreview.kind === "text" || previewDialog.showPdfPageText
                    enabled: !previewDialog.toolsOpen
                    clip: true
                    onHeightChanged: if (previewDialog.findReplacesHeading) Qt.callLater(revealMatch)
                    contentWidth: previewDialog.showPdfPageText || previewWrap.checked ? availableWidth
                        : Math.max(availableWidth, previewText.contentWidth + previewText.leftPadding + previewText.rightPadding)
                    ScrollBar.horizontal: ScrollBar {
                        policy: previewDialog.showPdfPageText || previewWrap.checked ? ScrollBar.AlwaysOff : ScrollBar.AsNeeded
                    }
                    property int highlightedStart: -1
                    property int highlightedEnd: -1

                    function revealMatch() {
                        if (highlightedStart >= 0 && previewText.selectionStart === highlightedStart
                                && previewText.selectionEnd === highlightedEnd)
                            previewText.deselect()
                        highlightedStart = -1
                        highlightedEnd = -1
                        const match = previewDialog.findView.match
                        if (!visible || !previewDialog.findOpen || !previewDialog.textFind
                                || match.start === undefined || match.end > previewText.length)
                            return
                        previewText.select(match.start, match.end)
                        highlightedStart = match.start
                        highlightedEnd = match.end
                        const scroll = contentItem
                        const rect = previewText.positionToRectangle(match.start)
                        const x = previewText.x + rect.x
                        const y = previewText.y + rect.y
                        if (!previewWrap.checked && (x < scroll.contentX || x + rect.width > scroll.contentX + scroll.width)) {
                            const stop = scroll.originX + Math.max(0, scroll.contentWidth - scroll.width)
                            scroll.contentX = Math.max(scroll.originX, Math.min(stop, x - 12))
                        }
                        if (y < scroll.contentY || y + rect.height > scroll.contentY + scroll.height) {
                            const stop = scroll.originY + Math.max(0, scroll.contentHeight - scroll.height)
                            scroll.contentY = Math.max(scroll.originY, Math.min(stop, y - 12))
                        }
                    }

                    TextArea {
                        id: previewText
                        Keys.onPressed: event => {
                            if (!selectedText.length && filePreview.multipleFiles)
                                previewDialog.navigateFile(event)
                        }
                        text: previewDialog.pdfPageTextOpen ? previewDialog.pdfPageTextView.text : filePreview.text
                        placeholderText: previewDialog.showPdfPageText
                            ? (previewDialog.pdfPageTextView.recognizing ? "Recognizing page text…"
                                : previewDialog.pdfPageTextView.busy || filePreview.busy ? "Reading page text…"
                                : previewDialog.pdfPageTextView.message) : ""
                        textFormat: TextEdit.PlainText
                        readOnly: true
                        selectByMouse: true
                        persistentSelection: previewDialog.findOpen || previewDialog.pdfPageTextOpen
                        wrapMode: previewDialog.showPdfPageText || previewWrap.checked ? TextEdit.Wrap : TextEdit.NoWrap
                        font: theme.editorFont
                        color: theme.tokens.colors.text
                        Accessible.name: previewDialog.showPdfPageText ? "PDF page text" : "File preview text"
                        Accessible.description: previewDialog.showPdfPageText
                            ? filePreview.name + ", page " + filePreview.page + ". "
                                + (previewDialog.pdfPageTextView.recognized ? "Recognized text. " : "") + placeholderText
                            : filePreview.name
                        Binding { target: previewText; property: "topPadding"; value: 0; when: previewDialog.findReplacesHeading }
                        Binding { target: previewText; property: "bottomPadding"; value: 0; when: previewDialog.findReplacesHeading }
                    }
                }
                BusyIndicator {
                    anchors.centerIn: parent
                    width: Math.min(implicitWidth, parent.width)
                    height: Math.min(implicitHeight, parent.height)
                    running: filePreview.busy
                    visible: running
                }
                Rectangle {
                    anchors.fill: parent
                    visible: previewImage.activeFocus && root.active
                    color: "transparent"
                    border.width: 2
                    border.color: theme.tokens.colors.focus
                }
                Rectangle {
                    anchors.fill: parent
                    visible: previewDialog.outlineOpen
                    color: theme.tokens.colors.surface
                    ListView {
                        id: pdfOutline
                        anchors.fill: parent
                        clip: true
                        activeFocusOnTab: visible
                        keyNavigationEnabled: true
                        model: previewDialog.outlineView.entries
                        Accessible.role: Accessible.List
                        Accessible.name: "PDF contents"
                        Accessible.description: outlineNotice.text
                        highlightMoveDuration: 0
                        onCountChanged: focusCurrentPage()
                        ScrollBar.vertical: ScrollBar {}
                        footer: Label {
                            width: pdfOutline.width
                            height: visible ? 24 : 0
                            visible: pdfOutline.count > 0 && previewDialog.outlineView.limited
                            leftPadding: 8
                            text: "Showing the first available bookmarks."
                            elide: Text.ElideRight
                        }
                        function focusCurrentPage() {
                            if (!count) return
                            const entry = model.findIndex(bookmark => bookmark.page === filePreview.page)
                            currentIndex = Math.max(0, entry)
                            positionViewAtIndex(currentIndex, ListView.Contain)
                        }
                        function activate(index) {
                            if (index < 0 || index >= count || !previewImageScroll.followDestination(model[index])) return
                            previewDialog.closeOutline()
                        }
                        Keys.onPressed: event => {
                            if ((event.modifiers & ~Qt.KeypadModifier) !== Qt.NoModifier) return
                            const step = Math.max(1, Math.floor(height / 24) - 1)
                            switch (event.key) {
                            case Qt.Key_Space:
                            case Qt.Key_Return:
                            case Qt.Key_Enter:
                                if (!event.isAutoRepeat) activate(currentIndex)
                                break
                            case Qt.Key_Home: currentIndex = count ? 0 : -1; break
                            case Qt.Key_End: currentIndex = count - 1; break
                            case Qt.Key_PageUp: currentIndex = count ? Math.max(0, currentIndex - step) : -1; break
                            case Qt.Key_PageDown: currentIndex = Math.min(count - 1, currentIndex + step); break
                            default: return
                            }
                            event.accepted = true
                        }
                        delegate: ItemDelegate {
                            required property var modelData
                            required property int index
                            width: ListView.view.width
                            height: 24
                            leftPadding: 8 + 12 * Math.min(6, modelData.level)
                            rightPadding: 16
                            highlighted: ListView.isCurrentItem
                            activeFocusOnTab: false
                            Accessible.role: Accessible.ListItem
                            Accessible.name: modelData.title + ", page " + modelData.page
                            Accessible.selectable: true
                            Accessible.selected: highlighted
                            Accessible.onPressAction: pdfOutline.activate(index)
                            onClicked: pdfOutline.activate(index)
                            contentItem: RowLayout {
                                Label {
                                    Layout.fillWidth: true
                                    text: modelData.title
                                    textFormat: Text.PlainText
                                    elide: Text.ElideRight
                                    Accessible.ignored: true
                                }
                                Label {
                                    text: String(modelData.page)
                                    color: theme.tokens.colors.muted
                                    Accessible.ignored: true
                                }
                            }
                        }
                    }
                    Label {
                        id: outlineNotice
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter
                        leftPadding: 8
                        visible: !pdfOutline.count
                        text: previewDialog.outlineView.busy ? "Loading contents…"
                            : previewDialog.outlineView.error || (pdfOutline.count
                                ? (previewDialog.outlineView.limited ? "Showing the first available bookmarks." : "")
                                : (previewDialog.outlineView.limited ? "No page bookmarks found within the limit." : "No page bookmarks."))
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                    }
                }
                Label {
                    anchors.fill: parent
                    visible: previewDialog.shortPanel && !previewDialog.toolsOpen && !filePreview.busy
                             && !filePreview.passwordRequired && filePreview.status !== "ready"
                    text: filePreview.message
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    elide: Text.ElideRight
                    color: theme.tokens.colors.muted
                    verticalAlignment: Text.AlignVCenter
                }
                Rectangle {
                    anchors.fill: parent
                    visible: shortToolsScroll.visible
                    color: theme.tokens.colors.surface
                }
                TaskDialogScroll {
                    id: shortToolsScroll
                    anchors.fill: parent
                    visible: previewDialog.shortPanel && previewDialog.toolsOpen
                    body: GridLayout {
                        id: shortToolsBody
                        parent: shortToolsScroll.contentItem
                        width: shortToolsScroll.width
                        height: implicitHeight
                        columns: 1
                        rowSpacing: 4
                    }
                }
            }
        }
    }
    Connections {
        target: filePreview
        function onSettled() {
            if (root.previewPanel && root.previewPanel.pdfPageTextOpen) filePreview.loadPdfPageText()
        }
        function onChanged() {
            if (filePreview.opened) {
                if (!root.previewPanel)
                    root.previewPanel = previewFactory.createObject(root)
                const kind = filePreview.kind
                if (kind === "text" || kind === "pdf")
                    root.previewPanel.textFindButtonLabel = kind === "text"
                root.previewPanel.open()
                Qt.callLater(root.previewPanel.focusContent)
            } else if (root.previewPanel) {
                root.previewPanel.close()
            }
        }
    }
    property int operationOpening: 0
    component FileTaskDialog: Dialog {
        id: taskPanel
        property real shortPanelLimit: 180
        readonly property bool shortPanel: root.height < shortPanelLimit
        property real regularWidth: Math.min(650, root.width - 24)
        property real regularHeight: Math.min(430, root.contentItem.height - 24)
        property string shortHeading: title
        property bool showShortHeading: true
        readonly property alias shortPager: shortPagerSlot

        parent: shortPanel ? Overlay.overlay : root.contentItem
        x: parent ? (parent.width - width) / 2 : 0
        y: parent ? (parent.height - height) / 2 : 0
        width: shortPanel ? parent.width - 4 : regularWidth
        height: shortPanel ? parent.height - 4 : regularHeight
        modal: true

        Binding { target: taskPanel; property: "padding"; value: 3; when: taskPanel.shortPanel }
        Binding { target: taskPanel.footer; property: "padding"; value: 2; when: taskPanel.shortPanel && !!taskPanel.footer }
        Binding { target: taskPanel; property: "header"; value: taskPanel.showShortHeading ? shortTitle : null; when: taskPanel.shortPanel }
        RowLayout {
            id: shortTitle
            parent: null
            spacing: 4
            Label {
                Layout.fillWidth: true
                Layout.leftMargin: 5
                topPadding: 2
                bottomPadding: 2
                text: taskPanel.shortHeading
                textFormat: Text.PlainText
                font.bold: true
                elide: Text.ElideRight
            }
            RowLayout {
                id: shortPagerSlot
                Layout.rightMargin: 4
            }
        }
    }
    component TaskDialogScroll: Flickable {
        id: taskScroll
        required property Item body
        implicitWidth: body.implicitWidth
        implicitHeight: body.height
        contentWidth: width
        contentHeight: body.height
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        flickableDirection: Flickable.VerticalFlick
        interactive: contentHeight > height
        activeFocusOnTab: interactive

        function scrollTo(offset) {
            contentY = Math.max(originY, Math.min(offset, originY + Math.max(0, contentHeight - height)))
        }
        function revealFocus() {
            const focus = root.activeFocusItem
            let ancestor = focus
            while (ancestor && ancestor !== body) ancestor = ancestor.parent
            if (!ancestor || !interactive) return
            const top = focus.mapToItem(taskScroll, 0, 0).y
            if (top < 0) scrollTo(contentY + top)
            else if (top + focus.height > height) scrollTo(contentY + top + focus.height - height)
        }
        onHeightChanged: Qt.callLater(revealFocus)
        onContentHeightChanged: Qt.callLater(revealFocus)
        Connections {
            target: root
            enabled: taskScroll.visible
            function onActiveFocusItemChanged() { Qt.callLater(taskScroll.revealFocus) }
        }
        Keys.onPressed: event => {
            if (root.activeFocusItem !== taskScroll || !interactive) return
            switch (event.key) {
            case Qt.Key_PageDown: scrollTo(contentY + height); break
            case Qt.Key_PageUp: scrollTo(contentY - height); break
            case Qt.Key_Down: scrollTo(contentY + 24); break
            case Qt.Key_Up: scrollTo(contentY - 24); break
            default: return
            }
            event.accepted = true
        }
        ScrollBar.vertical: ScrollBar {}
    }

    FileTaskDialog {
        id: propertiesDialog
        objectName: "file-properties"
        title: qsTr("Properties")
        regularWidth: Math.min(450, root.width - 24)
        regularHeight: Math.min(325, root.contentItem.height - 16)
        standardButtons: Dialog.Close
        property var snapshot: ({})

        function showSelection() {
            const details = browser.selectedProperties()
            if (!details.key) return
            snapshot = details
            open()
        }

        Connections {
            target: browser
            enabled: propertiesDialog.visible
            function onChanged() {
                if (browser.busy) return
                const details = browser.selectedProperties()
                if (details.key !== propertiesDialog.snapshot.key) propertiesDialog.close()
                else propertiesDialog.snapshot = details
            }
            function onPathChanged() { propertiesDialog.close() }
        }

        onOpened: {
            if (propertiesScroll.interactive) propertiesScroll.forceActiveFocus(Qt.OtherFocusReason)
            else standardButton(Dialog.Close).forceActiveFocus(Qt.OtherFocusReason)
        }
        onClosed: Qt.callLater(() => {
            if (root.active && !root.chromeBlocked && !root.previewVisible) root.focusFiles()
        })

        contentItem: TaskDialogScroll {
            id: propertiesScroll
            objectName: "file-properties-scroll"
            body: propertiesFields
            GridLayout {
                id: propertiesFields
                width: propertiesScroll.width - 12
                columns: 2
                columnSpacing: theme.tokens.space.sm
                rowSpacing: theme.tokens.space.xs
                Repeater {
                    model: {
                        const detail = propertiesDialog.snapshot
                        if (!detail.key) return []
                        if (detail.items > 1) {
                            const rows = [[qsTr("Items"), String(detail.items)]]
                            if (detail.counts.files) rows.push([qsTr("Files"), String(detail.counts.files)])
                            if (detail.counts.folders) rows.push([qsTr("Folders"), String(detail.counts.folders)])
                            if (detail.counts.links) rows.push([qsTr("Links"), String(detail.counts.links)])
                            if (detail.counts.other) rows.push([qsTr("Other items"), String(detail.counts.other)])
                            if (detail.size) rows.push([qsTr("Total file size"), detail.size])
                            rows.push([qsTr("Location"), detail.location])
                            return [].concat(...rows)
                        }
                        const access = !detail.available ? qsTr("Unavailable")
                            : detail.readable ? (detail.writable ? qsTr("Read and write") : qsTr("Read only"))
                            : detail.writable ? qsTr("Write only") : qsTr("No access")
                        const rows = [
                            [qsTr("Name"), detail.name],
                            [qsTr("Kind"), qsTranslate("FilesKind", detail.type_label || "")],
                            [qsTr("Location"), detail.location],
                            [qsTr("Modified"), detail.modified],
                            [qsTr("Permissions"), detail.permissions],
                            [detail.link ? qsTr("Target access") : qsTr("Access"), access]
                        ]
                        if (detail.size) rows.splice(3, 0, [qsTr("Size"), detail.size])
                        return [].concat(...rows)
                    }
                    Label {
                        required property int index
                        required property string modelData
                        Layout.fillWidth: index % 2 === 1
                        Layout.alignment: Qt.AlignTop
                        textFormat: Text.PlainText
                        wrapMode: Text.WrapAnywhere
                        font.bold: index % 2 === 0
                        text: modelData
                    }
                }
                Button {
                    id: propertiesShowOriginal
                    Layout.columnSpan: 2
                    visible: propertiesDialog.snapshot.link === true
                    enabled: showOriginalAction.enabled
                    text: showOriginalAction.text
                    onClicked: {
                        propertiesDialog.close()
                        showOriginalAction.trigger()
                    }
                }
            }
        }
    }

    function taskDialog(operation) {
        if (operationDialog.visible || !fileTasks.prepare(operation)) return;
        operationOpening += 1;
        operationDialog.operation = operation;
        destination.text = fileTasks.suggestion;
        operationDialog.open();
        const opening = operationOpening;
        if (operation !== "trash") Qt.callLater(() => {
            if (!operationDialog.visible || operationOpening !== opening) return;
            destination.forceActiveFocus();
            if (operation === "rename") destination.select(0, fileTasks.renameSelectionEnd);
            else destination.selectAll();
        });
    }
    Shortcut {
        sequence: "F2"
        enabled: renameAction.enabled && !root.chromeBlocked && !root.previewVisible
        autoRepeat: false
        onActivated: renameAction.trigger()
    }
    Shortcut {
        sequence: "Ctrl+Shift+N"
        enabled: browser.canCreateFolder && !root.chromeBlocked && !root.previewVisible
        onActivated: root.taskDialog("mkdir")
    }
    FileTaskDialog {
        id: batchRenameDialog
        objectName: "batch-rename"
        title: qsTr("Batch Rename")
        regularWidth: Math.min(570, root.width - 24)
        regularHeight: Math.min(410, root.contentItem.height - 12)
        standardButtons: Dialog.Ok | Dialog.Cancel
        readonly property bool numbered: renameMethod.currentIndex === 1
        readonly property int firstNumber: renameStart.acceptableInput ? Number(renameStart.text) : 0
        readonly property var preview: fileTasks.batchRenamePreview(
            renameSearch.text, renameReplacement.text, numbered, firstNumber)
        readonly property bool ready: preview.items.length > 0

        function showSelection() {
            if (!fileTasks.prepareBatchRename()) return
            renameMethod.currentIndex = 0
            renameSearch.clear()
            renameReplacement.clear()
            renameStart.text = "1"
            open()
        }
        onOpened: {
            const button = standardButton(Dialog.Ok)
            button.text = qsTr("Rename")
            button.enabled = Qt.binding(() => batchRenameDialog.ready)
            renameSearch.forceActiveFocus(Qt.OtherFocusReason)
        }
        onAccepted: fileTasks.submitBatchRename(renameSearch.text, renameReplacement.text, numbered, firstNumber)
        onClosed: {
            fileTasks.dismissBatchRename()
            Qt.callLater(() => {
                if (root.active && !root.chromeBlocked && !root.previewVisible) root.focusFiles()
            })
        }
        contentItem: TaskDialogScroll {
            id: renameScroll
            body: ColumnLayout {
                parent: renameScroll.contentItem
                width: renameScroll.width
                height: Math.max(implicitHeight, renameScroll.height)
                spacing: batchRenameDialog.shortPanel ? 3 : theme.tokens.space.xs
                GridLayout {
                    id: renameFields
                    Layout.fillWidth: true
                    columns: 2
                    rowSpacing: batchRenameDialog.shortPanel ? 2 : theme.tokens.space.xs
                    Label { Layout.row: 0; Layout.column: 0; text: qsTr("Method"); visible: !batchRenameDialog.shortPanel }
                    ComboBox {
                        id: renameMethod
                        objectName: "batch-rename-method"
                        parent: batchRenameDialog.shortPanel ? batchRenameDialog.shortPager : renameFields
                        Layout.row: 0
                        Layout.column: 1
                        Layout.fillWidth: !batchRenameDialog.shortPanel
                        Accessible.name: qsTr("Rename method")
                        model: [qsTr("Replace Text"), qsTr("Add Numbers")]
                    }
                    Label { Layout.row: 1; Layout.column: 0; text: qsTr("Find"); visible: !batchRenameDialog.numbered }
                    TextField {
                        id: renameSearch
                        objectName: "batch-rename-find"
                        Accessible.name: qsTr("Find in file names")
                        Layout.row: 1
                        Layout.column: 1
                        Layout.fillWidth: true
                        visible: !batchRenameDialog.numbered
                        onAccepted: if (batchRenameDialog.ready) batchRenameDialog.accept()
                    }
                    Label { Layout.row: 2; Layout.column: 0; text: qsTr("Replace with"); visible: !batchRenameDialog.numbered }
                    TextField {
                        id: renameReplacement
                        objectName: "batch-rename-replacement"
                        Accessible.name: qsTr("Replacement text")
                        Layout.row: 2
                        Layout.column: 1
                        Layout.fillWidth: true
                        visible: !batchRenameDialog.numbered
                        onAccepted: if (batchRenameDialog.ready) batchRenameDialog.accept()
                    }
                    Label { Layout.row: 3; Layout.column: 0; text: qsTr("Start at"); visible: batchRenameDialog.numbered }
                    TextField {
                        id: renameStart
                        objectName: "batch-rename-start"
                        Accessible.name: qsTr("Starting number")
                        Layout.row: 3
                        Layout.column: 1
                        Layout.fillWidth: true
                        visible: batchRenameDialog.numbered
                        inputMethodHints: Qt.ImhDigitsOnly
                        validator: RegularExpressionValidator { regularExpression: /[1-9][0-9]{0,5}/ }
                        onAccepted: if (batchRenameDialog.ready) batchRenameDialog.accept()
                    }
                }
                Label {
                    Layout.fillWidth: true
                    text: batchRenameDialog.preview.error || (batchRenameDialog.ready
                        ? qsTr("%1 to rename · %2 unchanged").arg(batchRenameDialog.preview.items.length)
                            .arg(batchRenameDialog.preview.unchanged)
                        : qsTr("Enter text to find in the selected names."))
                    color: batchRenameDialog.preview.error ? theme.tokens.colors.errorStrong : palette.windowText
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                }
                ListView {
                    id: renamePreview
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumHeight: count > 0 ? 24 : 0
                    clip: true
                    model: batchRenameDialog.preview.items
                    activeFocusOnTab: count > 0
                    Accessible.role: Accessible.List
                    Accessible.name: qsTr("Proposed names")
                    ScrollBar.vertical: ScrollBar {}
                    delegate: RowLayout {
                        id: proposedName
                        required property var modelData
                        width: ListView.view.width - 12
                        Label {
                            Layout.fillWidth: true
                            Layout.preferredWidth: 1
                            text: proposedName.modelData.before
                            textFormat: Text.PlainText
                            elide: Text.ElideMiddle
                        }
                        Label { text: "→"; Accessible.ignored: true }
                        Label {
                            Layout.fillWidth: true
                            Layout.preferredWidth: 1
                            text: proposedName.modelData.after
                            textFormat: Text.PlainText
                            elide: Text.ElideMiddle
                        }
                    }
                }
            }
        }
    }
    FileTaskDialog {
        id: operationDialog
        regularHeight: Math.min(230, root.height - 24)
        regularWidth: Math.min(500, root.width - 24)
        property string operation: "copy"
        readonly property bool creatingFolder: operation === "mkdir"
        readonly property bool renaming: operation === "rename"
        readonly property bool validName: (!creatingFolder && !renaming) || fileTasks.validEntryName(destination.text)
        readonly property bool validDestination: validName && (!renaming || destination.text !== fileTasks.suggestion)
        readonly property string nameError: creatingFolder ? qsTr("Enter a folder name without a slash.")
            : qsTr("Enter a name without a slash.")
        title: creatingFolder ? "New Folder" : (operation === "trash" ? "Move to Trash"
            : operation.charAt(0).toUpperCase() + operation.slice(1))
        shortHeading: creatingFolder || !fileTasks.draftName ? title : qsTr("%1 · %2").arg(title).arg(fileTasks.draftName)
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: {
            const button = standardButton(Dialog.Ok)
            button.enabled = Qt.binding(() => operationDialog.validDestination)
            button.text = creatingFolder ? "Create" : qsTr("OK")
        }
        onAccepted: fileTasks.submit(destination.text)
        contentItem: GridLayout {
            columns: operationDialog.shortPanel && operationDialog.operation !== "trash" ? 2 : 1
            rowSpacing: operationDialog.shortPanel ? 2 : 5
            Label {
                Layout.fillWidth: true
                visible: !operationDialog.shortPanel
                text: fileTasks.draftName
                textFormat: Text.PlainText
                wrapMode: operationDialog.shortPanel ? Text.NoWrap : Text.WrapAnywhere
                maximumLineCount: operationDialog.shortPanel ? 1 : 3
                elide: Text.ElideMiddle
            }
            Label {
                Layout.fillWidth: !operationDialog.shortPanel || operationDialog.operation === "trash"
                Layout.maximumWidth: operationDialog.shortPanel && operationDialog.operation !== "trash" ? 124 : Infinity
                text: operationDialog.shortPanel && !operationDialog.validName ? operationDialog.nameError
                    : operationDialog.creatingFolder ? "Folder name" : (operationDialog.operation === "trash"
                    ? "You can undo this task from its history." : operationDialog.renaming
                    ? "New name" : fileTasks.draftBatch ? "Destination folder for all selected items"
                    : "Destination path, including the file name")
                color: operationDialog.shortPanel && !operationDialog.validName ? theme.tokens.colors.errorStrong : palette.windowText
                wrapMode: operationDialog.shortPanel ? Text.NoWrap : Text.WordWrap
                elide: Text.ElideRight
            }
            TextField {
                id: destination
                objectName: "task-destination"
                Layout.fillWidth: true
                visible: operationDialog.operation !== "trash"
                Accessible.name: operationDialog.creatingFolder ? "Folder name" : (operationDialog.renaming ? "New name" : "Task destination")
                Accessible.description: operationDialog.validName ? fileTasks.draftName : operationDialog.nameError
                selectByMouse: true
                onTextEdited: taskNotice.destinationEdited()
                onAccepted: if (operationDialog.validDestination) operationDialog.accept()
            }
            Label {
                Layout.fillWidth: true
                visible: !operationDialog.shortPanel && !operationDialog.validName
                text: operationDialog.nameError
                color: theme.tokens.colors.errorStrong
                wrapMode: Text.WordWrap
                Accessible.role: Accessible.AlertMessage
            }
        }
    }
    FileTaskDialog {
        id: conflictDialog
        regularWidth: Math.min(500, root.width - 24)
        regularHeight: Math.min(240, root.contentItem.height - 8)
        closePolicy: Popup.NoAutoClose
        title: "Destination already exists"
        onOpened: if (shortPanel) conflictScroll.forceActiveFocus(Qt.OtherFocusReason)
        contentItem: TaskDialogScroll {
            id: conflictScroll
            body: ColumnLayout {
                parent: conflictScroll.contentItem
                width: conflictScroll.width
                height: implicitHeight
                ScrollView {
                    id: conflictNameScroll
                    visible: !conflictDialog.shortPanel
                    Layout.fillWidth: true
                    Layout.preferredHeight: root.compactWidth ? Math.min(64, conflictName.implicitHeight) : conflictName.implicitHeight
                    contentWidth: width
                    clip: true
                    Label {
                        id: conflictName
                        width: conflictNameScroll.width
                        text: fileTasks.conflictName
                        textFormat: Text.PlainText
                        wrapMode: Text.WrapAnywhere
                    }
                }
                Label {
                    Layout.fillWidth: true
                    visible: conflictDialog.shortPanel
                    text: fileTasks.conflictName
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                }
                Label {
                    Layout.fillWidth: true
                    text: fileTasks.conflictCanReplace ? "Replace keeps the existing item in Trash for undo."
                        : fileTasks.conflictReplaceError
                    wrapMode: Text.WordWrap
                }
                CheckBox {
                    id: applyRemaining
                    Layout.fillWidth: true
                    text: "Apply to remaining conflicts of this kind"
                    visible: fileTasks.conflictCanApplyRemaining
                    contentItem: Label {
                        text: applyRemaining.text
                        font: applyRemaining.font
                        color: applyRemaining.palette.windowText
                        verticalAlignment: Text.AlignVCenter
                        readonly property real inset: applyRemaining.indicator ? applyRemaining.indicator.width + applyRemaining.spacing : 0
                        leftPadding: applyRemaining.mirrored ? 0 : inset
                        rightPadding: applyRemaining.mirrored ? inset : 0
                        wrapMode: Text.WordWrap
                    }
                }
                GridLayout {
                    columns: root.compactWidth ? 2 : 5
                    Button { id: keepBoth; text: "Keep both"; onClicked: fileTasks.choose("keep_both", applyRemaining.checked) }
                    Button {
                        id: replaceTask
                        text: "Replace"
                        enabled: fileTasks.conflictCanReplace
                        onClicked: fileTasks.choose("replace", applyRemaining.checked)
                    }
                    Button { id: skipTask; text: "Skip"; onClicked: fileTasks.choose("skip", applyRemaining.checked) }
                    Button { id: cancelConflict; text: "Cancel"; onClicked: fileTasks.choose("cancel", false) }
                    Button { id: closeConflict; text: "Close Files…"; onClicked: root.close() }
                }
            }
        }
    }
    Connections {
        target: fileTasks
        function onChanged() {
            if (fileTasks.conflict) {
                conflictDialog.open();
            } else {
                applyRemaining.checked = false;
                conflictDialog.close();
            }
        }
    }
    FileTaskDialog {
        id: closeTask
        regularWidth: Math.min(450, root.width - 24)
        regularHeight: Math.min(124, root.contentItem.height - 8)
        title: "Cancel the file task and close?"
        standardButtons: Dialog.Yes | Dialog.No
        contentItem: TaskDialogScroll {
            id: closeTaskScroll
            body: Label {
                parent: closeTaskScroll.contentItem
                width: closeTaskScroll.width
                text: "Files will wait for the worker to stop safely. A task already being committed may finish."
                wrapMode: Text.WordWrap
            }
        }
        onAccepted: browser.shutdown()
    }
    FileTaskDialog {
        id: historyDialog
        regularHeight: Math.min(450, root.contentItem.height - 24)
        title: "File task history"
        standardButtons: Dialog.Close
        readonly property var view: fileTasks.historyView
        readonly property int currentPage: view.page
        onCurrentPageChanged: Qt.callLater(historyViewport.view.positionViewAtBeginning)
        onOpened: historyViewport.view.positionViewAtBeginning()
        onClosed: fileTasks.dismissHistory()
        contentItem: ColumnLayout {
            RowLayout {
                parent: historyDialog.shortPanel ? historyDialog.shortPager : historyDialog.contentItem
                Layout.alignment: Qt.AlignHCenter
                visible: historyDialog.view.pages > 1
                PageButton {
                    id: historyNewer
                    label: "Newer"
                    symbol: "‹"
                    enabled: historyDialog.currentPage > 0 && !fileTasks.busy
                    onClicked: fileTasks.showHistoryPage(historyDialog.currentPage - 1)
                }
                Label { text: "Page " + (historyDialog.currentPage + 1) + " of " + historyDialog.view.pages }
                PageButton {
                    id: historyOlder
                    label: "Older"
                    symbol: "›"
                    enabled: historyDialog.currentPage + 1 < historyDialog.view.pages && !fileTasks.busy
                    onClicked: fileTasks.showHistoryPage(historyDialog.currentPage + 1)
                }
            }
            TaskResultsView {
                id: historyViewport
                objectName: "history-receipts"
                accessibleLabel: qsTr("File task receipts")
                readingContext: historyDialog.visible ? "history:" + historyDialog.currentPage : ""
                model: historyDialog.visible ? historyDialog.view.items : []
                delegate: ColumnLayout {
                    id: historyRow
                    required property var modelData
                    objectName: "history-row-" + modelData.id
                    width: ListView.view.width
                    Label { Layout.fillWidth: true; text: modelData.operation + " · " + modelData.state; textFormat: Text.PlainText }
                    Button { objectName: "review-recovery-" + modelData.id; text: "Review recovery…"; visible: modelData.can_recover; enabled: !fileTasks.busy; onClicked: fileTasks.reviewRecovery(modelData.id) }
                    Button { text: "Undo"; visible: modelData.undo; enabled: !fileTasks.busy; onClicked: fileTasks.undo(modelData.id) }
                    Label { Layout.fillWidth: true; text: modelData.source; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.fillWidth: true; text: modelData.destination; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.fillWidth: true; visible: !!modelData.message; text: modelData.message; textFormat: Text.PlainText; wrapMode: Text.WordWrap }
                    Label { Layout.fillWidth: true; visible: !!modelData.recovery; text: modelData.recovery; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                }
            }
        }
    }
    FileTaskDialog {
        id: recoveryDialog
        regularHeight: Math.min(430, root.height - 24)
        title: "Review file task recovery"
        standardButtons: fileTasks.recoveryPlan.can_apply ? Dialog.Ok | Dialog.Cancel : Dialog.Close
        onAccepted: fileTasks.applyRecovery()
        onRejected: fileTasks.dismissRecovery()
        contentItem: ScrollView {
            clip: true
            contentWidth: availableWidth
            ColumnLayout {
                width: parent.width
                Label { Layout.fillWidth: true; text: fileTasks.recoveryPlan.message || ""; textFormat: Text.PlainText; wrapMode: Text.WordWrap }
                Repeater {
                    model: fileTasks.recoveryPlan.actions || []
                    delegate: Label { required property string modelData; Layout.fillWidth: true; text: modelData; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                }
            }
        }
    }
    Connections { target: fileTasks; function onChanged() {
        if (fileTasks.recoveryPlan.target_id && !fileTasks.busy) recoveryDialog.open();
        else recoveryDialog.close();
    } }
    FileTaskDialog {
        id: queueDialog
        title: "File task queue"
        standardButtons: Dialog.Close
        onOpened: queueViewport.view.positionViewAtBeginning()
        readonly property var view: fileTasks.queueView
        onClosed: {
            fileTasks.dismissQueue()
            Qt.callLater(() => {
                if (root.active && !root.chromeBlocked && !root.previewVisible) root.focusFiles()
            })
        }
        readonly property int page: view.page
        onPageChanged: Qt.callLater(queueViewport.view.positionViewAtBeginning)
        contentItem: ColumnLayout {
            RowLayout {
                parent: queueDialog.shortPanel ? queueDialog.shortPager : queueDialog.contentItem
                Layout.alignment: Qt.AlignHCenter
                visible: queueDialog.view.pages > 1
                PageButton {
                    id: queueNewer
                    label: qsTr("Newer")
                    symbol: "‹"
                    enabled: !queueDialog.view.loading && queueDialog.page > 0
                    onClicked: fileTasks.showQueuePage(queueDialog.page - 1)
                }
                Label { text: qsTr("Page %1 of %2").arg(queueDialog.page + 1).arg(queueDialog.view.pages) }
                PageButton {
                    id: queueOlder
                    label: qsTr("Older")
                    symbol: "›"
                    enabled: !queueDialog.view.loading && queueDialog.page + 1 < queueDialog.view.pages
                    onClicked: fileTasks.showQueuePage(queueDialog.page + 1)
                }
            }
            TaskResultsView {
                id: queueViewport
                objectName: "file-task-queue"
                accessibleLabel: qsTr("File task queue entries")
                readingContext: queueDialog.visible ? "queue:" + queueDialog.page : ""
                view.spacing: 10
                model: queueDialog.visible ? queueDialog.view.batches : []
                delegate: GridLayout {
                    required property var modelData
                    width: ListView.view.width
                    objectName: "queue-row-" + modelData.id
                    columns: queueDialog.shortPanel ? 2 : 1
                    Label {
                        Layout.fillWidth: true
                        text: (modelData.retry_of ? "Retry · " : "") + modelData.operation_name + " · " + modelData.state.replace(/_/g, " ") + " · " + modelData.finished + " / " + modelData.total + " processed"
                        textFormat: Text.PlainText
                        wrapMode: Text.WordWrap
                    }
                    GridLayout {
                        columns: root.compactWidth ? 2 : 4
                        Button { objectName: "details-batch-" + modelData.id; text: "Details"; onClicked: fileTasks.reviewBatch(modelData.id) }
                        Button {
                            objectName: "cancel-batch-" + modelData.id
                            text: modelData.cancel_requested ? "Cancelling…" : "Cancel batch"
                            visible: modelData.state === "queued" || modelData.state === "running"
                            enabled: !modelData.cancel_requested
                            onClicked: fileTasks.cancelBatch(modelData.id)
                        }
                        Button { objectName: "resume-batch-" + modelData.id; text: "Resume unstarted"; visible: modelData.can_resume; enabled: !fileTasks.busy; onClicked: fileTasks.resumeBatch(modelData.id) }
                        Button { objectName: "undo-batch-" + modelData.id; text: "Undo completed"; visible: modelData.can_undo_completed && fileTasks.undoingBatch !== modelData.id; enabled: !fileTasks.busy; onClicked: fileTasks.undoBatch(modelData.id) }
                        Button { text: "Stop undo"; visible: fileTasks.undoingBatch === modelData.id; onClicked: fileTasks.cancel() }
                    }
                    Label { Layout.columnSpan: queueDialog.shortPanel ? 2 : 1; Layout.fillWidth: true; text: "Completed " + (modelData.counts.completed || 0) + " · Skipped " + (modelData.counts.skipped || 0) + " · Failed " + (modelData.counts.failed || 0) + " · Cancelled " + (modelData.counts.cancelled || 0) + " · Undone " + (modelData.counts.undone || 0) + " · Recovered " + (modelData.counts.recovered || 0) + " · Needs attention " + (modelData.counts.needs_attention || 0); textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.columnSpan: queueDialog.shortPanel ? 2 : 1; Layout.fillWidth: true; visible: !!modelData.message; text: modelData.message; textFormat: Text.PlainText; wrapMode: Text.WordWrap }
                }
            }
        }
    }
    component TaskResultsView: Frame {
        id: viewport
        required property string accessibleLabel
        property string readingContext: ""
        property alias model: results.model
        property alias delegate: results.delegate
        readonly property alias view: results
        onReadingContextChanged: results.resetReadingAnchor()
        readonly property var scrollState: ({
            y: results.contentY - results.originY,
            atBeginning: results.atYBeginning,
            atEnd: results.atYEnd,
            focused: viewport.activeFocus
        })

        Layout.fillWidth: true
        Layout.fillHeight: true
        padding: 2
        focusPolicy: results.count > 0 ? Qt.TabFocus : Qt.NoFocus
        Accessible.role: Accessible.List
        Accessible.name: accessibleLabel

        background: Rectangle {
            color: "transparent"
            border.color: theme.tokens.colors.focus
            border.width: viewport.activeFocus ? 2 : 0
        }
        Keys.onPressed: event => {
            if (!activeFocus || event.modifiers !== Qt.NoModifier) return
            const page = Math.max(32, results.height - 32)
            switch (event.key) {
            case Qt.Key_Up: results.scrollBy(-32); break
            case Qt.Key_Down: results.scrollBy(32); break
            case Qt.Key_PageUp: results.scrollBy(-page); break
            case Qt.Key_PageDown: results.scrollBy(page); break
            case Qt.Key_Home: results.cancelFlick(); results.positionViewAtBeginning(); break
            case Qt.Key_End: results.cancelFlick(); results.positionViewAtEnd(); break
            default: return
            }
            event.accepted = true
        }
        contentItem: ListView {
            id: results
            clip: true
            spacing: 8
            keyNavigationEnabled: false

            property real readingWidth: 0
            property var readingAnchor: null
            property bool reflowing: false

            function readingPosition() {
                if (!count || width <= 0 || height <= 0) return null
                const x = contentX + Math.min(1, width / 2)
                const y = Math.max(contentY, originY)
                let index = indexAt(x, y)
                if (index < 0) index = indexAt(x, y + spacing)
                const item = itemAtIndex(index)
                if (!item || !item.height) return null
                return { index: index, id: item.modelData.id, position: item.modelData.position, height: item.height,
                         inset: Math.max(0, y - item.y), atEnd: atYEnd && !atYBeginning }
            }
            function rememberReadingAnchor() {
                if (!viewport.readingContext || reflowing || width !== readingWidth) return
                const current = readingPosition()
                if (current) readingAnchor = current
            }
            function resetReadingAnchor() {
                readingAnchor = null
                readingWidth = width
                reflowing = false
                Qt.callLater(rememberReadingAnchor)
            }
            function restoreReadingAnchor() {
                if (!reflowing) return
                const anchor = readingAnchor
                const index = anchor ? model.findIndex(row => row.id === anchor.id) : -1
                if (index >= 0) {
                    forceLayout()
                    if (anchor.atEnd) {
                        positionViewAtEnd()
                    } else {
                        positionViewAtIndex(index, ListView.Beginning)
                        forceLayout()
                        const item = itemAtIndex(index)
                        if (item) scrollBy(item.height * anchor.inset / anchor.height)
                    }
                }
                readingWidth = width
                reflowing = false
                rememberReadingAnchor()
            }
            onWidthChanged: {
                if (!viewport.readingContext) return
                reflowing = true
                cancelFlick()
                Qt.callLater(restoreReadingAnchor)
            }
            onContentYChanged: rememberReadingAnchor()
            onMovementEnded: rememberReadingAnchor()

            function scrollBy(amount) {
                cancelFlick()
                const end = originY + Math.max(0, contentHeight - height)
                contentY = Math.max(originY, Math.min(contentY + amount, end))
            }
            ScrollBar.vertical: ScrollBar {}
        }
    }
    component PageButton: Button {
        required property string label
        required property string symbol
        text: root.compactWidth ? symbol : label
        Layout.preferredWidth: root.height < 180 ? 30 : root.compactWidth ? 40 : implicitWidth
        Accessible.name: label + " page"
        ToolTip.text: Accessible.name
        ToolTip.visible: root.compactWidth && hovered && enabled
    }
    component TrashActionButton: Button {
        id: trashAction
        background: TrashButtonFace {}
        DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
        Binding on implicitWidth {
            when: root.compactWidth
            value: Math.max(56, trashAction.implicitContentWidth + trashAction.leftPadding + trashAction.rightPadding)
        }
    }
    component TrashCaption: Label {
        property string glyph: ""
        text: root.compactWidth && glyph ? "" : parent.text
        color: parent.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        Accessible.ignored: true
        ToolbarGlyph {
            visible: root.compactWidth && !!parent.glyph
            anchors.centerIn: parent
            scale: 0.85
            symbol: parent.glyph
            ink: parent.color
            cutout: theme.tokens.colors.surface
        }
    }
    component TrashButtonFace: Rectangle {
        implicitWidth: root.height < 180 ? 0 : root.compactWidth ? 32 : 72
        implicitHeight: root.height < 180 ? 22 : 28
        radius: height / 2
        color: !parent.enabled ? "transparent" : parent.down ? theme.tokens.colors.selection
            : parent.hovered ? theme.tokens.colors.sidebar : theme.tokens.colors.surface
        border.width: parent.visualFocus ? 2 : 1
        border.color: parent.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
    }
    FileTaskDialog {
        id: trashBrowser
        background: Rectangle {
            radius: trashBrowser.shortPanel ? 8 : theme.tokens.radius.window
            color: theme.tokens.colors.window
            border.width: 1
            border.color: theme.tokens.colors.border
        }
        header: Label {
            text: trashBrowser.title
            horizontalAlignment: Text.AlignHCenter
            topPadding: 12
            font.pixelSize: theme.tokens.font.body + 2
            font.weight: Font.DemiBold
            color: theme.tokens.colors.text
        }
        title: qsTr("Trash")
        focus: true
        standardButtons: Dialog.Close
        readonly property var view: fileTasks.trashView
        readonly property var selection: fileTasks.trashSelection
        readonly property int page: view.page || 0
        readonly property int pages: view.pages || 1
        readonly property bool stackedActions: (shortPanel || root.shortBrowser) && width < 460
        readonly property bool inlineActions: (shortPanel || root.shortBrowser) && !stackedActions
        readonly property bool showPages: !shortPanel || pages > 1
        readonly property int emptyCount: fileTasks.trashEmptyCount
        readonly property string loadedFilter: view.query || ""
        readonly property string nameFilter: trashNameFilter.text
        readonly property bool waiting: view.loading || nameFilter !== loadedFilter
        property bool filterOpen: false
        property int pendingFocusRow: -1

        function focusRow(index) {
            if (!opened || trashDelete.visible || trashRestoreTo.visible) return false
            const list = trashContents.view
            if (!list.count) {
                const target = filterOpen ? trashNameFilter : trashRefresh
                target.forceActiveFocus(Qt.OtherFocusReason)
                return true
            }
            list.cancelFlick()
            list.currentIndex = Math.min(Math.max(index, 0), list.count - 1)
            list.positionViewAtIndex(list.currentIndex, ListView.Contain)
            list.forceLayout()
            if (!list.currentItem) return false
            list.currentItem.entryFocus.forceActiveFocus(Qt.OtherFocusReason)
            return true
        }
        function focusCurrentRow() { focusRow(trashContents.view.currentIndex) }
        function requestPage(number, index) {
            if (waiting) return
            pendingFocusRow = index
            fileTasks.showTrashPage(number, nameFilter)
        }
        function updateFilterAndFocus() {
            if (!opened || view.loading || trashFilterDelay.running) return
            if (nameFilter !== loadedFilter) {
                fileTasks.showTrashPage(0, nameFilter)
            } else if (pendingFocusRow >= 0 && focusRow(pendingFocusRow)) {
                pendingFocusRow = -1
            }
        }
        function openFilter() {
            filterOpen = true
            pendingFocusRow = -1
            trashNameFilter.forceActiveFocus(Qt.ShortcutFocusReason)
            trashNameFilter.selectAll()
        }
        function clearFilter() {
            filterOpen = false
            trashNameFilter.clear()
            trashFilterDelay.stop()
            pendingFocusRow = 0
            updateFilterAndFocus()
        }
        function prepareStartupReview() {
            if (!root.reviewEmptyTrashOnOpen || !root.active || !opened || view.loading) return
            root.reviewEmptyTrashOnOpen = false
            if (view.total > 0 && !view.error) {
                pendingFocusRow = -1
                fileTasks.prepareEmptyTrash()
            }
        }
        onViewChanged: {
            if (view.loading) return
            if (pendingFocusRow >= 0 || nameFilter !== loadedFilter) Qt.callLater(updateFilterAndFocus)
            if (root.reviewEmptyTrashOnOpen) Qt.callLater(prepareStartupReview)
        }
        Timer {
            id: trashFilterDelay
            interval: 200
            onTriggered: trashBrowser.updateFilterAndFocus()
        }
        Shortcut {
            sequence: "Ctrl+F"
            enabled: trashBrowser.opened && !trashRestoreTo.visible && !trashDelete.visible
            autoRepeat: false
            onActivated: trashBrowser.openFilter()
        }
        Connections {
            target: trashContents.view
            function onCurrentItemChanged() {
                if (trashBrowser.pendingFocusRow >= 0 && !trashBrowser.waiting)
                    Qt.callLater(trashBrowser.updateFilterAndFocus)
            }
        }
        onOpened: requestPage(0, 0)
        onClosed: {
            root.reviewEmptyTrashOnOpen = false
            pendingFocusRow = -1
            trashFilterDelay.stop()
            filterOpen = false
            trashNameFilter.clear()
            fileTasks.dismissTrash()
            Qt.callLater(() => {
                if (root.active && !root.chromeBlocked) root.focusFiles()
            })
        }
        onEmptyCountChanged: {
            if (opened && emptyCount > 0) {
                if (nameFilter.length) {
                    fileTasks.discardEmptyTrash()
                    return
                }
                trashDelete.emptyCount = emptyCount
                trashDelete.selectedCount = 0
                trashDelete.open()
            }
        }
        footer: DialogButtonBox {
            background: Item {}
            delegate: Button {
                background: TrashButtonFace {}
                leftPadding: trashBrowser.shortPanel ? 4 : 14
                rightPadding: leftPadding
            }
            TrashActionButton {
                id: trashRestoreSelected
                objectName: "trash-restore-selected"
                text: root.compactWidth ? qsTr("Restore") : qsTr("Restore Selected")
                Accessible.name: qsTr("Restore selected items")
                visible: trashBrowser.selection.count > 0
                enabled: !trashBrowser.waiting && trashBrowser.selection.original
                onClicked: {
                    if (!fileTasks.restoreSelectedTrash()) return
                    trashBrowser.close()
                    Qt.callLater(root.focusFiles)
                }
            }
            TrashActionButton {
                id: trashRestoreSelectedTo
                objectName: "trash-restore-selected-to"
                text: root.compactWidth ? qsTr("Restore To…") : qsTr("Restore Selected To…")
                Accessible.name: qsTr("Restore selected items to a folder")
                visible: trashBrowser.selection.count > 0
                enabled: !trashBrowser.waiting && trashBrowser.selection.alternate
                onClicked: {
                    if (!fileTasks.prepareRestoreTrashSelectionTo()) return
                    trashRestoreTo.itemName = qsTr("%1 selected").arg(trashBrowser.selection.count)
                    trashRestoreFolder.text = fileTasks.restoreTrashFolder()
                    trashRestoreTo.open()
                }
            }
            TrashActionButton {
                id: trashDeleteSelected
                objectName: "trash-delete-selected"
                text: root.compactWidth ? qsTr("Delete…") : qsTr("Delete Selected…")
                Accessible.name: qsTr("Delete all selected items from Trash")
                visible: trashBrowser.selection.count > 0
                enabled: !trashBrowser.waiting
                onClicked: {
                    const count = fileTasks.prepareDeleteTrashSelection()
                    if (!count) return
                    trashDelete.emptyCount = 0
                    trashDelete.selectedCount = count
                    trashDelete.open()
                }
            }
        }
        contentItem: ColumnLayout {
            RowLayout {
                id: trashPager
                parent: trashBrowser.shortPanel ? trashBrowser.shortPager : trashBrowser.contentItem
                Layout.fillWidth: true
                PageButton {
                    id: trashPrevious
                    visible: trashBrowser.showPages
                    contentItem: TrashCaption { glyph: "back" }
                    background: TrashButtonFace {}
                    label: qsTr("Previous")
                    symbol: "‹"
                    enabled: !trashBrowser.waiting && trashBrowser.page > 0
                    onClicked: trashBrowser.requestPage(trashBrowser.page - 1, 0)
                }
                Label {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    horizontalAlignment: Text.AlignHCenter
                    elide: Text.ElideRight
                    visible: trashBrowser.showPages || trashBrowser.selection.count > 0
                    readonly property string pageText: qsTr("%1 of %2").arg(trashBrowser.page + 1).arg(trashBrowser.pages)
                    text: trashBrowser.selection.count
                        ? qsTr("%1 · %2 selected").arg(pageText).arg(trashBrowser.selection.count) : pageText
                    Accessible.name: pageText
                }
                PageButton {
                    id: trashNext
                    visible: trashBrowser.showPages
                    contentItem: TrashCaption { glyph: "forward" }
                    background: TrashButtonFace {}
                    label: qsTr("Next")
                    symbol: "›"
                    enabled: !trashBrowser.waiting && trashBrowser.page + 1 < trashBrowser.pages
                    onClicked: trashBrowser.requestPage(trashBrowser.page + 1, 0)
                }
                Button {
                    id: trashRefresh
                    contentItem: TrashCaption { glyph: "refresh" }
                    background: TrashButtonFace {}
                    objectName: "trash-refresh"
                    text: root.compactWidth ? "↻" : qsTr("Refresh")
                    Accessible.name: qsTr("Refresh Trash")
                    Layout.preferredWidth: trashBrowser.shortPanel ? 30 : implicitWidth
                    enabled: !trashBrowser.waiting
                    onClicked: trashBrowser.requestPage(trashBrowser.page, Math.max(0, trashContents.view.currentIndex))
                }
                Button {
                    id: trashFilterButton
                    contentItem: TrashCaption { glyph: trashBrowser.filterOpen ? "closeTab" : "search" }
                    background: TrashButtonFace {}
                    objectName: "trash-filter-button"
                    text: trashBrowser.filterOpen ? (root.compactWidth ? "×" : qsTr("Clear Filter"))
                                                  : (root.compactWidth ? "⌕" : qsTr("Filter"))
                    Accessible.name: trashBrowser.filterOpen ? qsTr("Clear Trash filter") : qsTr("Filter Trash by name")
                    Layout.preferredWidth: trashBrowser.shortPanel ? 30 : implicitWidth
                    onClicked: trashBrowser.filterOpen ? trashBrowser.clearFilter() : trashBrowser.openFilter()
                }
                Button {
                    id: emptyTrash
                    contentItem: TrashCaption {}
                    leftPadding: trashBrowser.shortPanel ? 4 : 10
                    rightPadding: leftPadding
                    background: TrashButtonFace {}
                    text: root.compactWidth ? qsTr("Empty…") : qsTr("Empty Trash…")
                    Accessible.name: qsTr("Empty Trash")
                    visible: !trashBrowser.shortPanel || !trashBrowser.filterOpen
                    enabled: !trashBrowser.waiting && !trashBrowser.nameFilter.length && trashBrowser.view.total > 0
                    onClicked: fileTasks.prepareEmptyTrash()
                }
            }
            RowLayout {
                parent: trashBrowser.shortPanel ? trashPager : trashBrowser.contentItem
                Layout.fillWidth: !trashBrowser.shortPanel
                Layout.preferredWidth: trashBrowser.shortPanel ? 100 : -1
                visible: trashBrowser.filterOpen
                TextField {
                    id: trashNameFilter
                    leftPadding: 28
                    rightPadding: 10
                    color: theme.tokens.colors.text
                    background: Rectangle {
                        implicitHeight: trashBrowser.shortPanel ? 24 : 30
                        radius: height / 2
                        color: theme.tokens.colors.surface
                        border.color: trashNameFilter.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                        border.width: trashNameFilter.activeFocus ? 2 : 1
                        ToolbarGlyph {
                            anchors.left: parent.left
                            anchors.leftMargin: 6
                            anchors.verticalCenter: parent.verticalCenter
                            scale: 0.75
                            symbol: "search"
                            ink: theme.tokens.colors.muted
                            cutout: parent.color
                        }
                    }
                    objectName: "trash-name-filter"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    placeholderText: qsTr("Filter Trash by name")
                    Accessible.name: placeholderText
                    maximumLength: 256
                    selectByMouse: true
                    onTextEdited: {
                        trashBrowser.pendingFocusRow = -1
                        trashFilterDelay.restart()
                    }
                    onAccepted: {
                        trashFilterDelay.stop()
                        trashBrowser.pendingFocusRow = 0
                        trashBrowser.updateFilterAndFocus()
                    }
                    Keys.onEscapePressed: event => {
                        event.accepted = true
                        trashBrowser.clearFilter()
                    }
                }
                Label {
                    visible: !trashBrowser.shortPanel && !trashBrowser.waiting
                        && trashBrowser.nameFilter.length > 0 && trashBrowser.view.total > 0
                    text: qsTr("%1 matches").arg(trashBrowser.view.total)
                }
            }
            Label {
                id: trashStatus
                readonly property bool spacious: !trashBrowser.shortPanel && !trashContents.visible
                    && trashBrowser.contentItem.height >= 185 && !trashBrowser.view.error
                Layout.fillWidth: true
                Layout.fillHeight: spacious
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
                topPadding: spacious && !trashBrowser.nameFilter.length && !trashBrowser.waiting ? 72 : 0
                font.weight: spacious ? Font.DemiBold : Font.Normal
                color: theme.tokens.colors.text
                Luma.PlatformIcon {
                    visible: trashStatus.spacious && !trashBrowser.nameFilter.length && !trashBrowser.waiting
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: Math.round((parent.height - parent.topPadding - parent.contentHeight) / 2)
                    width: 64
                    height: width
                    source: visible ? "../ui/icons/dock-trash.png" : ""
                }
                visible: trashBrowser.waiting || !!trashBrowser.view.error || !trashContents.view.count
                wrapMode: Text.WordWrap
                text: trashBrowser.waiting ? qsTr("Checking Trash…")
                    : trashBrowser.view.error || (trashBrowser.nameFilter.length ? qsTr("No matching names") : qsTr("Trash is empty"))
            }
            Label {
                Layout.fillWidth: true
                visible: !!trashBrowser.selection.error
                text: trashBrowser.selection.error
                wrapMode: Text.WordWrap
                Accessible.role: Accessible.AlertMessage
            }
            TaskResultsView {
                id: trashContents
                visible: view.count > 0 && trashBrowser.nameFilter === trashBrowser.loadedFilter
                objectName: "trash-results"
                accessibleLabel: qsTr("Items in Trash")
                focusPolicy: Qt.NoFocus
                readingContext: trashBrowser.visible ? "trash:" + trashBrowser.page + ":" + trashBrowser.loadedFilter : ""
                model: fileTasks.trashItems
                Item {
                    id: trashSelectionNotice
                    anchors.fill: parent
                    readonly property bool available: root.active && trashBrowser.opened
                        && !trashRestoreTo.visible && !trashDelete.visible
                    property int count: -1
                    property bool legacy: false
                    visible: legacy && available && count === trashBrowser.selection.count
                    Accessible.role: Accessible.Notification
                    Accessible.name: qsTr("%1 selected").arg(count)
                    Accessible.focusable: false

                    function announce() {
                        legacy = false
                        count = trashBrowser.selection.count
                        trashSelectionDelay.interval = browser.has_announcement_listener() ? 250 : 850
                        trashSelectionDelay.restart()
                    }
                    onAvailableChanged: if (!available) {
                        trashSelectionDelay.stop()
                        legacy = false
                    }
                    Timer {
                        id: trashSelectionDelay
                        onTriggered: {
                            if (!trashSelectionNotice.available || trashSelectionNotice.count !== trashBrowser.selection.count)
                                return
                            if (browser.has_announcement_listener())
                                trashContents.Accessible.announce(trashSelectionNotice.Accessible.name, Accessible.Polite)
                            else
                                trashSelectionNotice.legacy = true
                        }
                    }
                }
                delegate: GridLayout {
                    id: trashRow
                    required property int index
                    required property var modelData
                    readonly property bool current: ListView.isCurrentItem
                    readonly property Item entryFocus: trashSelect.visible && trashSelect.enabled ? trashSelect : trashItemTitle
                    readonly property bool rowFocused: trashSelect.activeFocus || trashItemTitle.activeFocus
                        || trashRestoreOriginal.activeFocus || trashRestoreAlternate.activeFocus || trashPurge.activeFocus
                    objectName: "trash-item-" + modelData.id
                    width: ListView.view.width
                    readonly property bool nameTruncated: trashItemTitle.truncated
                    readonly property alias locationLabel: trashLocation
                    readonly property alias locationHint: trashLocationHint
                    columns: trashBrowser.inlineActions ? 2 : 1
                    onRowFocusedChanged: if (rowFocused) {
                        const list = trashContents.view
                        if (list.currentIndex === index) return
                        list.currentIndex = index
                        list.positionViewAtIndex(index, ListView.Contain)
                    }
                    Keys.onPressed: event => {
                        if (trashBrowser.waiting) return
                        const list = trashContents.view
                        if (event.modifiers === Qt.ControlModifier) {
                            if (event.key !== Qt.Key_PageUp && event.key !== Qt.Key_PageDown) return
                            event.accepted = true
                            const target = trashBrowser.page + (event.key === Qt.Key_PageUp ? -1 : 1)
                            if (!event.isAutoRepeat && target >= 0 && target < trashBrowser.pages)
                                trashBrowser.requestPage(target, 0)
                            return
                        }
                        if (event.modifiers !== Qt.NoModifier) return
                        const rowsPerView = Math.max(1, Math.floor(list.height / (height + list.spacing)))
                        let target = index
                        switch (event.key) {
                        case Qt.Key_Up: --target; break
                        case Qt.Key_Down: ++target; break
                        case Qt.Key_Home: target = 0; break
                        case Qt.Key_End: target = list.count - 1; break
                        case Qt.Key_PageUp: target -= rowsPerView; break
                        case Qt.Key_PageDown: target += rowsPerView; break
                        default: return
                        }
                        event.accepted = true
                        trashBrowser.focusRow(target)
                    }
                    RowLayout {
                        Layout.row: 0
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        objectName: "trash-item-name"
                        CheckBox {
                            id: trashSelect
                            objectName: "select-trash-" + modelData.id
                            Layout.preferredWidth: 22
                            Layout.minimumWidth: 22
                            padding: 0
                            focusPolicy: trashRow.current ? Qt.StrongFocus : Qt.ClickFocus
                            Accessible.name: qsTr("Select %1").arg(modelData.name)
                            Accessible.description: modelData.location
                            checked: trashBrowser.selection.ids.indexOf(modelData.id) >= 0
                            enabled: !trashBrowser.waiting && (checked || trashBrowser.selection.count < trashBrowser.selection.limit)
                            onToggled: {
                                const before = trashBrowser.selection.count
                                fileTasks.selectTrashItem(modelData.id, checked)
                                if (trashBrowser.selection.count !== before) trashSelectionNotice.announce()
                            }
                        }
                        Label {
                            id: trashItemTitle
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: modelData.name
                            textFormat: Text.PlainText
                            wrapMode: trashBrowser.inlineActions ? Text.NoWrap : Text.WrapAnywhere
                            elide: Text.ElideRight
                            font.bold: true
                            activeFocusOnTab: trashRow.current && trashRow.entryFocus === trashItemTitle
                            Accessible.description: !trashSelect.enabled && !trashBrowser.waiting ? qsTr("Selection limit reached") : ""
                            background: Rectangle {
                                color: "transparent"
                                border.color: theme.tokens.colors.focus
                                border.width: trashItemTitle.activeFocus ? 2 : 0
                            }
                        }
                    }
                    Label {
                        id: trashLocation
                        Layout.row: trashBrowser.stackedActions ? 2 : 1
                        Layout.columnSpan: trashBrowser.inlineActions ? 2 : 1
                        Layout.fillWidth: true
                        color: theme.tokens.colors.muted
                        font.pixelSize: trashBrowser.stackedActions ? theme.tokens.font.small : theme.tokens.font.body
                        text: modelData.location || qsTr("Original location unavailable")
                        textFormat: Text.PlainText
                        Layout.minimumWidth: 0
                        wrapMode: trashBrowser.stackedActions ? Text.NoWrap : Text.WrapAnywhere
                        elide: trashBrowser.stackedActions ? Text.ElideMiddle : Text.ElideNone
                        HoverHandler { id: locationHover }
                        Luma.WindowHint {
                            id: trashLocationHint
                            verticalPadding: 4
                            appearance: theme
                            // Leave room above the path for the margin, padding and pointer.
                            lineLimit: locationHover.hovered ? Math.max(1, Math.floor(
                                (trashLocation.mapToItem(null, 0, 0).y - margins - 2 * verticalPadding - 5)
                                / Math.ceil(pathMetrics.height))) : 3
                            FontMetrics { id: pathMetrics; font: trashLocationHint.contentItem.font }
                            y: -height - 5
                            visible: locationHover.hovered && trashLocation.truncated && trashBrowser.opened
                                && !trashContents.view.moving && !trashBrowser.waiting
                                && !trashDelete.visible && !trashRestoreTo.visible
                            text: trashLocation.text
                        }
                    }
                    Label {
                        Layout.row: trashBrowser.stackedActions ? 3 : 2
                        Layout.columnSpan: trashBrowser.inlineActions ? 2 : 1
                        Layout.fillWidth: true
                        color: theme.tokens.colors.muted
                        font.pixelSize: trashBrowser.stackedActions ? theme.tokens.font.small : theme.tokens.font.body
                        visible: !!modelData.deleted
                        text: qsTr("Deleted %1").arg(modelData.deleted.replace("T", " "))
                        textFormat: Text.PlainText
                    }
                    RowLayout {
                        Layout.row: trashBrowser.inlineActions ? 0 : trashBrowser.stackedActions ? 1 : 3
                        Layout.column: trashBrowser.inlineActions ? 1 : 0
                        objectName: "trash-item-actions"
                        Button {
                            id: trashRestoreOriginal
                            background: TrashButtonFace {}
                            objectName: "restore-trash-" + modelData.id
                            text: qsTr("Restore")
                            focusPolicy: trashRow.current ? Qt.StrongFocus : Qt.ClickFocus
                            Accessible.description: modelData.location
                            visible: modelData.can_restore
                            enabled: !trashBrowser.waiting
                            onClicked: root.restoreTrashItem(modelData.id)
                        }
                        Button {
                            id: trashRestoreAlternate
                            background: TrashButtonFace {}
                            objectName: "restore-trash-to-" + modelData.id
                            text: qsTr("Restore To…")
                            focusPolicy: trashRow.current ? Qt.StrongFocus : Qt.ClickFocus
                            Accessible.description: modelData.name
                            visible: modelData.can_restore_to
                            enabled: !trashBrowser.waiting
                            onClicked: {
                                if (!fileTasks.prepareRestoreTrashTo(modelData.id)) return
                                trashRestoreTo.itemName = modelData.name
                                trashRestoreFolder.text = fileTasks.restoreTrashFolder()
                                trashRestoreTo.open()
                            }
                        }
                        Button {
                            id: trashPurge
                            background: TrashButtonFace {}
                            objectName: "delete-trash-" + modelData.id
                            text: root.compactWidth ? qsTr("Delete…") : qsTr("Delete Permanently…")
                            focusPolicy: trashRow.current ? Qt.StrongFocus : Qt.ClickFocus
                            Accessible.name: qsTr("Delete permanently")
                            Accessible.description: modelData.location || modelData.name
                            enabled: !trashBrowser.waiting
                            onClicked: {
                                trashDelete.emptyCount = 0
                                trashDelete.selectedCount = 0
                                trashDelete.itemId = modelData.id
                                trashDelete.itemName = modelData.name
                                trashDelete.open()
                            }
                        }
                    }
                }
            }
        }
    }
    FileTaskDialog {
        id: trashRestoreTo
        property string itemName
        property bool browseError: false
        readonly property bool browsing: fileTasks.trashRestoreBrowsing
        readonly property bool validFolder: fileTasks.validRestoreTrashFolder(trashRestoreFolder.text)
        title: qsTr("Restore To")
        shortHeading: qsTr("Restore %1 to folder").arg(itemName)
        regularWidth: Math.min(500, root.contentItem.width - 24)
        regularHeight: Math.min(180, root.contentItem.height - 16)
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: {
            browseError = false
            const button = standardButton(Dialog.Ok)
            button.text = qsTr("Restore")
            button.enabled = Qt.binding(() => trashRestoreTo.validFolder && !trashRestoreTo.browsing)
            trashRestoreFolder.forceActiveFocus(Qt.OtherFocusReason)
            trashRestoreFolder.selectAll()
        }
        onRejected: {
            fileTasks.discardRestoreTrashTo()
            Qt.callLater(trashBrowser.focusCurrentRow)
        }
        onAccepted: {
            if (!fileTasks.restoreTrashTo(trashRestoreFolder.text)) return
            trashBrowser.close()
            Qt.callLater(root.focusFiles)
        }
        onBrowsingChanged: if (!browsing && opened)
            Qt.callLater(() => trashRestoreFolder.forceActiveFocus(Qt.OtherFocusReason))
        Connections {
            target: fileTasks
            function onRestoreFolderPicked(folder) { trashRestoreFolder.text = folder }
        }
        contentItem: ColumnLayout {
            Label {
                Layout.fillWidth: true
                visible: !trashRestoreTo.shortPanel
                text: trashRestoreTo.itemName
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
            }
            RowLayout {
                Layout.fillWidth: true
                TextField {
                    id: trashRestoreFolder
                    Layout.fillWidth: true
                    objectName: "trash-restore-folder"
                    placeholderText: qsTr("Absolute folder path")
                    Accessible.name: qsTr("Destination folder")
                    readOnly: trashRestoreTo.browsing
                    selectByMouse: true
                    onAccepted: if (trashRestoreTo.validFolder && !trashRestoreTo.browsing) trashRestoreTo.accept()
                }
                Button {
                    id: trashRestoreBrowse
                    text: qsTr("Browse…")
                    Accessible.name: qsTr("Browse for a destination folder")
                    enabled: !trashRestoreTo.browsing
                    onClicked: trashRestoreTo.browseError = !fileWindows.browseRestoreFolder(browser, trashRestoreFolder.text)
                }
            }
            Label {
                Layout.fillWidth: true
                visible: trashRestoreTo.browseError
                text: qsTr("The folder chooser could not open. Enter the destination path.")
                wrapMode: Text.WordWrap
                Accessible.role: Accessible.AlertMessage
            }
        }
    }
    component TrashReviewButton: Button {
        id: reviewButton
        property bool destructive: false
        implicitWidth: trashDelete.roomy ? 134 : Math.max(implicitContentWidth + leftPadding + rightPadding, 72)
        implicitHeight: trashDelete.roomy ? 34 : 26
        contentItem: Label {
            text: reviewButton.text
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            font.weight: Font.Medium
            color: reviewButton.activeFocus && !reviewButton.destructive ? theme.tokens.colors.onAccent
                : reviewButton.destructive ? theme.tokens.colors.errorStrong : theme.tokens.colors.text
        }
        background: Rectangle {
            radius: height / 2
            color: reviewButton.activeFocus && !reviewButton.destructive
                ? (reviewButton.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
                : reviewButton.down || reviewButton.hovered ? theme.tokens.colors.sidebar : theme.tokens.colors.panel
            border.width: reviewButton.activeFocus && reviewButton.destructive ? 2 : theme.highContrast ? 1 : 0
            border.color: reviewButton.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
    }
    FileTaskDialog {
        id: trashDelete
        property string itemId
        property string itemName
        property int emptyCount: 0
        property int selectedCount: 0
        title: emptyCount > 0 ? qsTr("Empty Trash")
            : selectedCount > 0 ? qsTr("Delete Selection") : qsTr("Delete Permanently")
        shortHeading: emptyCount > 0 || selectedCount > 0 ? title : itemName
        readonly property bool roomy: emptyCount > 0 && root.contentItem.width >= 360 && root.contentItem.height >= 268
        regularWidth: roomy ? 324 : Math.min(440, root.contentItem.width - 24)
        regularHeight: roomy ? 236 : Math.min(174, root.contentItem.height - 16)
        background: Rectangle {
            radius: trashDelete.roomy ? 24 : 12
            color: theme.tokens.colors.surface
            border.color: theme.tokens.colors.border
        }
        header: Column {
            topPadding: trashDelete.roomy ? 24 : 10
            spacing: 12
            Rectangle {
                visible: trashDelete.roomy
                anchors.horizontalCenter: parent.horizontalCenter
                width: 54
                height: 54
                radius: 16
                color: theme.tokens.colors.panel
                Canvas {
                    anchors.centerIn: parent
                    width: 72
                    height: 72
                    scale: 0.5
                    readonly property color ink: theme.tokens.colors.errorStrong
                    onInkChanged: requestPaint()
                    onPaint: {
                        const p = getContext("2d")
                        p.reset()
                        p.scale(2, 2)
                        p.lineJoin = "round"
                        p.lineCap = "round"
                        p.lineWidth = 2.3
                        p.strokeStyle = ink
                        p.beginPath()
                        p.moveTo(5, 9); p.lineTo(31, 9)
                        p.moveTo(14, 5); p.lineTo(22, 5)
                        p.moveTo(8, 10); p.lineTo(10, 31); p.lineTo(26, 31); p.lineTo(28, 10)
                        p.moveTo(15, 15); p.lineTo(15, 25)
                        p.moveTo(21, 15); p.lineTo(21, 25)
                        p.stroke()
                    }
                }
            }
            Label {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                font.pixelSize: trashDelete.roomy ? 17 : 14
                font.bold: true
                text: trashDelete.title
            }
        }
        onOpened: trashDeleteCancel.forceActiveFocus(Qt.OtherFocusReason)
        onClosed: {
            if (emptyCount > 0) fileTasks.discardEmptyTrash()
            if (selectedCount > 0) fileTasks.discardDeleteTrashSelection()
            Qt.callLater(trashBrowser.focusCurrentRow)
        }
        footer: DialogButtonBox {
            alignment: Qt.AlignHCenter
            padding: trashDelete.roomy ? 18 : 6
            spacing: 10
            background: Item {}
            TrashReviewButton {
                id: trashDeleteCancel
                text: qsTr("Cancel")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
                focusPolicy: Qt.StrongFocus
                KeyNavigation.tab: trashDeleteAccept
                KeyNavigation.backtab: trashDeleteAccept
                Keys.onReturnPressed: trashDelete.reject()
                Keys.onEnterPressed: trashDelete.reject()
            }
            TrashReviewButton {
                id: trashDeleteAccept
                destructive: true
                text: trashDelete.emptyCount > 0 ? qsTr("Empty Trash") : qsTr("Delete")
                DialogButtonBox.buttonRole: DialogButtonBox.DestructiveRole
                focusPolicy: Qt.StrongFocus
                KeyNavigation.tab: trashDeleteCancel
                KeyNavigation.backtab: trashDeleteCancel
                Keys.onReturnPressed: trashDelete.accept()
                Keys.onEnterPressed: trashDelete.accept()
                onClicked: trashDelete.accept()
            }
        }
        onAccepted: {
            let submitted
            if (emptyCount > 0) submitted = fileTasks.emptyTrash()
            else if (selectedCount > 0) submitted = fileTasks.deleteSelectedTrash()
            else submitted = fileTasks.deleteTrashItem(itemId)
            if (submitted) {
                trashBrowser.close()
                Qt.callLater(root.focusFiles)
            }
        }
        contentItem: ColumnLayout {
            Label {
                Layout.fillWidth: true
                visible: !trashDelete.shortPanel && trashDelete.emptyCount === 0 && trashDelete.selectedCount === 0
                text: trashDelete.itemName
                textFormat: Text.PlainText
                maximumLineCount: 2
                elide: Text.ElideMiddle
                wrapMode: Text.WrapAnywhere
            }
            Label {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                color: theme.tokens.colors.muted
                text: (trashDelete.roomy && trashDelete.emptyCount === 1
                    ? qsTr("Permanently delete 1 item from Trash?")
                    : trashDelete.selectedCount === 1 ? qsTr("Permanently delete the selected item?")
                    : trashDelete.selectedCount > 1
                    ? qsTr("Permanently delete all %1 selected items?").arg(trashDelete.selectedCount)
                    : trashDelete.emptyCount > 1
                        ? qsTr("Permanently delete %1 items from Trash?").arg(trashDelete.emptyCount)
                        : qsTr("This will permanently delete the item from Trash."))
                    + (trashDelete.roomy ? "\n" + qsTr("This action can’t be undone.") : "")
                wrapMode: Text.WordWrap
            }
        }
    }
    FileTaskDialog {
        id: batchDetailsDialog
        title: "Batch item results"
        shortHeading: qsTr("Results")
        standardButtons: Dialog.Close
        readonly property string detailsBatch: fileTasks.batchDetails.id || ""
        readonly property int currentPage: fileTasks.batchDetails.page || 0
        readonly property int pageCount: fileTasks.batchDetails.pages || 1
        readonly property bool reviewOnly: !!fileTasks.batchDetails.review_only
        readonly property string pathQuery: fileTasks.batchDetails.path_query || ""
        property bool editingPathQuery: false
        function closePathSearch(apply) {
            if (apply) fileTasks.searchBatchPaths(batchPathInput.text)
            editingPathQuery = false
            batchPathSearch.forceActiveFocus(Qt.OtherFocusReason)
        }
        onDetailsBatchChanged: Qt.callLater(batchDetailsViewport.view.positionViewAtBeginning)
        onCurrentPageChanged: Qt.callLater(batchDetailsViewport.view.positionViewAtBeginning)
        onReviewOnlyChanged: Qt.callLater(batchDetailsViewport.view.positionViewAtBeginning)
        onPathQueryChanged: Qt.callLater(batchDetailsViewport.view.positionViewAtBeginning)
        onClosed: editingPathQuery = false
        onRejected: fileTasks.dismissBatch()
        footer: DialogButtonBox {
            Button {
                id: resultsFilter
                text: {
                    if (batchDetailsDialog.editingPathQuery) return qsTr("Cancel")
                    if (!batchDetailsDialog.reviewOnly) return qsTr("Needs review")
                    return batchDetailsDialog.shortPanel ? qsTr("All items")
                        : qsTr("All items (%1 to review)").arg(fileTasks.batchDetails.matches)
                }
                enabled: !!fileTasks.batchDetails.id && !fileTasks.batchDetailsLoading
                DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
                onClicked: {
                    if (batchDetailsDialog.editingPathQuery) batchDetailsDialog.closePathSearch(false)
                    else fileTasks.toggleBatchReviewFilter()
                }
            }
            Button {
                id: batchPathSearch
                text: batchDetailsDialog.editingPathQuery ? qsTr("Apply")
                    : batchDetailsDialog.pathQuery ? qsTr("Edit search") : qsTr("Search…")
                Accessible.description: batchDetailsDialog.pathQuery
                enabled: !!fileTasks.batchDetails.id && !fileTasks.batchDetailsLoading
                DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
                onClicked: {
                    if (batchDetailsDialog.editingPathQuery) {
                        batchDetailsDialog.closePathSearch(true)
                    } else {
                        batchPathInput.text = batchDetailsDialog.pathQuery
                        batchDetailsDialog.editingPathQuery = true
                        batchPathInput.forceActiveFocus(Qt.OtherFocusReason)
                        batchPathInput.selectAll()
                    }
                }
            }
        }
        contentItem: ColumnLayout {
            RowLayout {
                Layout.fillWidth: true
                visible: batchDetailsDialog.editingPathQuery
                TextField {
                    id: batchPathInput
                    Layout.fillWidth: true
                    maximumLength: 256
                    selectByMouse: true
                    placeholderText: qsTr("Source or destination path")
                    Accessible.name: placeholderText
                    onAccepted: batchDetailsDialog.closePathSearch(true)
                    Keys.onEscapePressed: batchDetailsDialog.closePathSearch(false)
                }
                Button {
                    text: qsTr("Clear")
                    enabled: batchPathInput.length > 0
                    onClicked: {
                        batchPathInput.clear()
                        batchPathInput.forceActiveFocus(Qt.OtherFocusReason)
                    }
                }
            }
            Label {
                Layout.fillWidth: true
                visible: !batchDetailsDialog.editingPathQuery && text.length > 0
                text: fileTasks.batchResultPending ? qsTr("Locating result…") : fileTasks.batchResultError
                wrapMode: Text.WordWrap
                Accessible.role: fileTasks.batchResultError ? Accessible.AlertMessage : Accessible.StaticText
            }
            Label {
                Layout.fillWidth: true
                Layout.fillHeight: true
                visible: !batchDetailsDialog.editingPathQuery && (batchDetailsDialog.pathQuery || batchDetailsDialog.reviewOnly)
                    && !fileTasks.batchDetails.matches
                text: batchDetailsDialog.pathQuery ? qsTr("No matching paths") : qsTr("No items need review")
                verticalAlignment: Text.AlignVCenter
                wrapMode: Text.WordWrap
            }
            Button {
                id: retryOriginButton
                parent: batchDetailsDialog.shortPanel ? batchDetailsDialog.shortPager : batchDetailsDialog.contentItem
                visible: !batchDetailsDialog.editingPathQuery && !!fileTasks.batchDetails.retry_origin
                enabled: !fileTasks.batchDetailsLoading
                text: qsTr("Original batch")
                onClicked: fileTasks.showRetryOrigin()
            }
            RowLayout {
                id: pageControls
                parent: batchDetailsDialog.shortPanel ? batchDetailsDialog.shortPager : batchDetailsDialog.contentItem
                Layout.alignment: Qt.AlignHCenter
                Layout.fillWidth: root.compactWidth && !batchDetailsDialog.shortPanel
                visible: !batchDetailsDialog.editingPathQuery && batchDetailsDialog.pageCount > 1
                PageButton {
                    id: detailsFirst
                    label: "First"
                    symbol: "«"
                    enabled: detailsPrevious.enabled
                    onClicked: fileTasks.showBatchPage(0)
                }
                PageButton {
                    id: detailsPrevious
                    label: "Previous"
                    symbol: "‹"
                    enabled: batchDetailsDialog.currentPage > 0 && !fileTasks.batchDetailsLoading
                    onClicked: fileTasks.showBatchPage(batchDetailsDialog.currentPage - 1)
                }
                Label {
                    id: detailsPageLabel
                    Layout.fillWidth: root.compactWidth
                    horizontalAlignment: Text.AlignHCenter
                    text: "Page " + (batchDetailsDialog.currentPage + 1) + " of " + batchDetailsDialog.pageCount
                }
                PageButton {
                    id: detailsNext
                    label: "Next"
                    symbol: "›"
                    enabled: batchDetailsDialog.currentPage + 1 < batchDetailsDialog.pageCount && !fileTasks.batchDetailsLoading
                    onClicked: fileTasks.showBatchPage(batchDetailsDialog.currentPage + 1)
                }
                PageButton {
                    id: detailsLast
                    label: "Last"
                    symbol: "»"
                    enabled: detailsNext.enabled
                    onClicked: fileTasks.showBatchPage(batchDetailsDialog.pageCount - 1)
                }
            }
            TaskResultsView {
                id: batchDetailsViewport
                objectName: "batch-item-results"
                accessibleLabel: qsTr("Batch item results")
                visible: !batchDetailsDialog.editingPathQuery && !!fileTasks.batchDetails.matches
                readingContext: batchDetailsDialog.visible && fileTasks.batchDetails.id
                    ? JSON.stringify([fileTasks.batchDetails.id, batchDetailsDialog.reviewOnly,
                        batchDetailsDialog.currentPage, batchDetailsDialog.pathQuery]) : ""
                model: fileTasks.batchDetails.items || []
                delegate: ColumnLayout {
                    required property var modelData
                    width: ListView.view.width
                    objectName: "batch-item-" + modelData.id
                    Label {
                        Layout.fillWidth: true
                        text: (modelData.position + 1) + " · " + modelData.state.replace(/_/g, " ")
                        textFormat: Text.PlainText
                        wrapMode: Text.WordWrap
                    }
                    GridLayout {
                        columns: root.compactWidth ? 2 : 3
                        Button {
                            objectName: "show-result-" + modelData.id
                            text: qsTr("Show Result")
                            Accessible.description: modelData.destination
                            visible: modelData.can_show_result
                            enabled: !fileTasks.batchDetailsLoading && !fileTasks.batchResultPending
                            onClicked: fileTasks.showBatchResult(modelData.id)
                        }
                        Button { text: "Undo"; visible: modelData.undo; enabled: !fileTasks.busy && !fileTasks.batchResultPending; onClicked: fileTasks.undo(modelData.id) }
                        Button { text: "Review recovery…"; visible: modelData.can_recover; enabled: !fileTasks.busy && !fileTasks.batchResultPending; onClicked: fileTasks.reviewRecovery(modelData.id) }
                        Button { objectName: "retry-item-" + modelData.id; text: "Retry"; visible: modelData.can_retry; enabled: !fileTasks.busy && !fileTasks.batchResultPending; onClicked: fileTasks.retryFailedItem(modelData.id) }
                        Button {
                            objectName: "show-retry-" + modelData.id
                            text: qsTr("Show retry")
                            visible: !!modelData.retry_batch
                            enabled: !fileTasks.batchDetailsLoading
                            onClicked: fileTasks.showBatchRetry(modelData.id)
                        }
                    }
                    Label { Layout.fillWidth: true; text: modelData.source; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.fillWidth: true; text: modelData.destination; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.fillWidth: true; visible: !!modelData.message; text: modelData.message; textFormat: Text.PlainText; wrapMode: Text.WordWrap }
                }
            }
        }
    }
    Connections {
        target: fileTasks
        function onChanged() {
            if (fileTasks.batchDetails.id) batchDetailsDialog.open()
            else batchDetailsDialog.close()
        }
        function onBatchResultRevealed() { queueDialog.close() }
        function onBatchDetailFocusRequested(batchId, itemId) {
            Qt.callLater(() => {
                if (!batchDetailsDialog.visible || batchDetailsDialog.detailsBatch !== batchId) return
                const view = batchDetailsViewport.view
                const index = view.model.findIndex(row => row.id === itemId)
                if (index < 0) return
                view.forceLayout()
                view.positionViewAtIndex(index, ListView.Beginning)
                batchDetailsViewport.forceActiveFocus(Qt.OtherFocusReason)
            })
        }
    }
    Action { id: copyAction; text: "Copy…"; enabled: browser.selectedCount > 0; onTriggered: root.taskDialog("copy") }
    Action { id: moveAction; text: "Move…"; enabled: copyAction.enabled; onTriggered: root.taskDialog("move") }
    Action {
        id: renameAction
        text: browser.selectedCount > 1 ? qsTr("Batch Rename…") : qsTr("Rename…")
        enabled: browser.selectedCount > 0 && browser.canCreateFolder && !browser.busy
        onTriggered: {
            if (browser.selectedCount > 1) batchRenameDialog.showSelection()
            else root.taskDialog("rename")
        }
    }
    Action { id: trashAction; text: "Trash…"; enabled: copyAction.enabled; onTriggered: root.taskDialog("trash") }
    Action {
        id: browseTrashAction
        text: qsTr("Open Trash…")
        onTriggered: {
            if (actionsMenu.visible) {
                actionsMenu.openTrashOnClose = true
                actionsMenu.close()
            } else {
                Qt.callLater(trashBrowser.open)
            }
        }
    }
    Action { id: undoAction; text: qsTr("Undo"); enabled: fileTasks.canUndo; onTriggered: fileTasks.undoLatest() }
    Action { id: historyAction; text: qsTr("History"); onTriggered: { fileTasks.reloadHistory(); historyDialog.open(); } }
    Action {
        id: queueAction
        text: qsTr("Queue") + (fileTasks.queuedCount ? " (" + fileTasks.queuedCount + ")" : "")
        onTriggered: {
            fileTasks.reloadQueue()
            queueDialog.open()
        }
    }
    Action { id: newFolderAction; text: qsTr("New Folder…"); enabled: browser.canCreateFolder; onTriggered: root.taskDialog("mkdir") }
    Action { id: openWithAction; text: qsTr("Open With…"); enabled: copyAction.enabled; onTriggered: fileOpener.showSelected() }
    Action { id: copyFilesAction; text: qsTr("Copy Files"); enabled: copyAction.enabled; onTriggered: fileTasks.copyFiles() }
    Action {
        id: propertiesAction
        text: qsTr("Properties")
        enabled: browser.selectedCount > 0 && !browser.busy
        onTriggered: propertiesDialog.showSelection()
    }
    Action {
        id: showOriginalAction
        text: qsTr("Show Original")
        enabled: browser.canShowOriginal
        onTriggered: browser.showOriginal()
    }
    Shortcut {
        sequences: ["Alt+Return", "Alt+Enter"]
        enabled: propertiesAction.enabled && root.listShortcutEnabled
        autoRepeat: false
        onActivated: propertiesAction.trigger()
    }
    Action {
        id: duplicateAction
        text: qsTr("Duplicate")
        enabled: copyAction.enabled && browser.canCreateFolder && !browser.busy
        onTriggered: fileTasks.duplicateFiles()
    }
    Shortcut {
        sequence: "Ctrl+Shift+D"
        enabled: duplicateAction.enabled && root.listShortcutEnabled
        autoRepeat: false
        onActivated: duplicateAction.trigger()
    }
    Action {
        id: cutFilesAction
        text: qsTr("Cut Files")
        enabled: copyFilesAction.enabled && browser.canCreateFolder && !browser.busy
        onTriggered: fileTasks.cutFiles()
    }
    Action {
        id: pasteFilesAction
        text: qsTr("Paste Files")
        enabled: fileClipboard.available && browser.canCreateFolder && !browser.busy
        onTriggered: fileTasks.pasteFiles()
    }
    Action { id: newWindowAction; text: qsTr("New Window"); onTriggered: fileWindows.newWindow(browser) }
    // The native menu temporarily takes keyboard focus. Keep availability
    // tied to the owning window's dialogs and drags through that transition.
    readonly property bool menuAvailable: !chromeBlocked && !root.previewVisible
        && !placesDrawer.visible && !actionsMenu.visible && !listing.Drag.active
        && !fileDrop.containsDrag && !tabs.Drag.active && !marquee.armed

    Action {
        id: toggleSidebar
        text: chrome.collapsed ? qsTr("Show Sidebar") : qsTr("Hide Sidebar")
        shortcut: "Ctrl+Alt+S"
        enabled: chrome.unified && root.menuAvailable && !favoriteList.dragKey && !favoriteOrderMenu.visible
        onTriggered: {
            // A focused location must not keep receiving keys after it disappears.
            for (let item = root.activeFocusItem; item; item = item.parent) {
                if (item === sidebar || item === sidebarButton) {
                    root.focusFiles()
                    break
                }
            }
            chrome.sidebarHidden = !chrome.sidebarHidden
        }
    }

    property bool showPathBar: true
    Action {
        id: togglePathBar
        text: root.showPathBar ? qsTr("Hide Path Bar") : qsTr("Show Path Bar")
        shortcut: "Ctrl+Alt+P"
        enabled: root.menuAvailable && !root.shortBrowser
        onTriggered: {
            if (root.showPathBar && root.activeFocusItem?.parent === trail)
                root.focusFiles()
            root.showPathBar = !root.showPathBar
        }
    }

    property bool showStatusBar: true
    Action {
        id: toggleStatusBar
        text: root.showStatusBar ? qsTr("Hide Status Bar") : qsTr("Show Status Bar")
        shortcut: "Ctrl+/"
        enabled: root.menuAvailable && !root.shortBrowser
        onTriggered: root.showStatusBar = !root.showStatusBar
    }

    function commandHint(command) {
        if (command === newWindowAction) return "Ctrl+N"
        if (command === newFolderAction) return "Ctrl+Shift+N"
        if (command === openWithAction) return "Ctrl+O"
        if (command === propertiesAction) return "Alt+Enter"
        if (command === cutFilesAction) return "Ctrl+X"
        if (command === copyFilesAction) return "Ctrl+C"
        if (command === pasteFilesAction) return "Ctrl+V"
        if (command === duplicateAction) return "Ctrl+Shift+D"
        if (command === renameAction) return "F2"
        if (command === togglePathBar) return "Ctrl+Alt+P"
        if (command === toggleStatusBar) return "Ctrl+/"
        if (command === toggleSidebar) return "Ctrl+Alt+S"
        return ""
    }
    component FileCommand: Platform.MenuItem {
        property string hint: root.commandHint(command)
        property Action command: null
        property string label: command ? command.text : ""
        property bool available: !command || command.enabled
        enabled: root.menuAvailable && available
        // A platform shortcut would compete with the window's existing binding.
        text: label + (hint ? "\t" + hint : "")
        onTriggered: if (enabled && command) command.trigger()
    }

    component PlaceCommand: FileCommand {
        id: destination
        required property string placeName
        readonly property int placeIndex: browser.places.findIndex(item =>
            item.standard && item.available && item.label === placeName)
        available: placeIndex >= 0 && !browser.busy && !browser.addressPending
        onTriggered: if (enabled) {
            browser.place(placeIndex)
            root.returnFromPlaces()
        }
        property Shortcut binding: Shortcut {
            sequence: destination.hint
            enabled: root.active && destination.enabled && destination.hint.length > 0
            autoRepeat: false
            onActivated: destination.triggered()
        }
    }

    component ViewCommand: FileCommand {
        required property bool icons
        readonly property bool chosen: fileWindows.iconView === icons
        checkable: true
        Component.onCompleted: checked = chosen
        onChosenChanged: checked = chosen
        onTriggered: {
            root.changeView(icons, true)
            // Qt toggles the native check even when reselecting the current mode.
            checked = chosen
        }
    }
    Platform.MenuBar {
        window: root
        Platform.Menu {
            id: exportedFileMenu
            onAboutToShow: chrome.presentedMenu = exportedFileMenu
            onAboutToHide: if (chrome.presentedMenu === exportedFileMenu) chrome.presentedMenu = null
            title: qsTr("File")
            FileCommand { command: newWindowAction }
            FileCommand { label: qsTr("New Tab"); hint: "Ctrl+T"; available: browser.canAddTab; onTriggered: browser.newTab() }
            FileCommand { command: newFolderAction }
            Platform.MenuSeparator {}
            FileCommand { command: openWithAction }
            FileCommand { command: propertiesAction }
            Platform.MenuSeparator {}
            FileCommand { label: qsTr("Reopen Closed Tab"); hint: "Ctrl+Shift+T"; available: root.canReopenTab; onTriggered: root.reopenTab(false) }
            FileCommand { label: root.closeCommandLabel; hint: "Ctrl+W"; onTriggered: root.closeCurrentTab() }
        }
        Platform.Menu {
            id: exportedEditMenu
            onAboutToShow: chrome.presentedMenu = exportedEditMenu
            onAboutToHide: if (chrome.presentedMenu === exportedEditMenu) chrome.presentedMenu = null
            title: qsTr("Edit")
            FileCommand { command: cutFilesAction }
            FileCommand { command: copyFilesAction }
            FileCommand { command: pasteFilesAction }
            Platform.MenuSeparator {}
            FileCommand { command: duplicateAction }
            FileCommand { command: renameAction }
            Platform.MenuSeparator {}
            FileCommand { label: qsTr("Find by Name"); hint: "Ctrl+F"; onTriggered: root.openNameFilter(true) }
        }
        Platform.Menu {
            id: exportedViewMenu
            onAboutToShow: chrome.presentedMenu = exportedViewMenu
            onAboutToHide: if (chrome.presentedMenu === exportedViewMenu) chrome.presentedMenu = null
            title: qsTr("View")
            ViewCommand { label: qsTr("As Icons"); hint: "Ctrl+1"; icons: true }
            ViewCommand { label: qsTr("As List"); hint: "Ctrl+2"; icons: false }
            Platform.MenuSeparator {}
            FileCommand {
                label: qsTr("Show Hidden Files"); hint: "Ctrl+H"
                checkable: true
                checked: browser.showHidden
                onTriggered: browser.setHidden(!browser.showHidden)
            }
            Platform.MenuSeparator {}
            FileCommand { command: toggleSidebar }
            FileCommand { command: togglePathBar }
            FileCommand { command: toggleStatusBar }
            Platform.MenuSeparator {}
            FileCommand { label: qsTr("Refresh"); hint: "Ctrl+R"; onTriggered: browser.refresh() }
        }
        Platform.Menu {
            id: exportedGoMenu
            onAboutToShow: chrome.presentedMenu = exportedGoMenu
            onAboutToHide: if (chrome.presentedMenu === exportedGoMenu) chrome.presentedMenu = null
            title: qsTr("Go")
            FileCommand { label: qsTr("Back"); hint: "Alt+Left"; available: browser.canBack; onTriggered: browser.back() }
            FileCommand { label: qsTr("Forward"); hint: "Alt+Right"; available: browser.canForward; onTriggered: browser.forward() }
            FileCommand { label: qsTr("Parent Folder"); hint: "Alt+Up"; onTriggered: browser.up() }
            Platform.MenuSeparator {}
            PlaceCommand { placeName: "Home"; label: qsTr("Home"); hint: "Ctrl+Shift+H" }
            PlaceCommand { placeName: "Desktop"; label: qsTr("Desktop"); hint: "" }
            PlaceCommand { placeName: "Documents"; label: qsTr("Documents"); hint: "Ctrl+Shift+O" }
            PlaceCommand { placeName: "Downloads"; label: qsTr("Downloads"); hint: "Ctrl+Alt+L" }
            Platform.MenuSeparator {}
            FileCommand { label: qsTr("Go to Folder…"); hint: "Ctrl+Shift+G"; onTriggered: root.locate(true) }
            FileCommand { command: browseTrashAction }
        }
    }
    component ActionRowFill: Rectangle {
        required property MenuItem entry
        radius: theme.tokens.radius.medium
        color: entry.enabled && (entry.highlighted || entry.down)
            ? theme.tokens.colors.accent : "transparent"
    }
    component ActionRowLabel: Item {
        required property MenuItem entry
        property string hint: ""
        readonly property bool selected: entry.enabled && (entry.highlighted || entry.down)
        implicitHeight: Math.max(20, label.implicitHeight)
        Label {
            id: label
            anchors.verticalCenter: parent.verticalCenter
            width: parent.width - (shortcut.visible ? shortcut.width + 12 : 0)
            text: parent.entry.text
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: !parent.entry.enabled ? theme.tokens.colors.disabled
                : parent.selected ? theme.tokens.colors.onAccent : theme.tokens.colors.text
        }
        Label {
            id: shortcut
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            text: parent.hint
            visible: text.length > 0 && label.implicitWidth + implicitWidth + 12 <= parent.width
            color: !parent.entry.enabled || parent.selected ? label.color : theme.tokens.colors.muted
            Accessible.ignored: true
        }
    }
    component CompactMenuItem: FileActionRow {
        included: true
        keyboardMenu: actionsMenu
    }
    component CompactActionItem: CompactMenuItem {
        id: actionItem
        hint: root.commandHint(command)
        required property Action command
        text: command.text
        // Read availability while the menu is visible and preserve it through closing.
        Binding on enabled {
            when: actionsMenu.visible
            value: command.enabled
            restoreMode: Binding.RestoreNone
        }
        onTriggered: command.trigger(actionItem)
    }
    component ListingWarning: Label {
        Layout.fillWidth: true
        Layout.margins: 12
        visible: text.length > 0
        textFormat: Text.PlainText
        color: theme.tokens.colors.errorStrong
        wrapMode: Text.Wrap
        Accessible.role: Accessible.AlertMessage
    }
    // Share one popup across virtualized rows. Only abbreviated cells track hover.
    component DetailHover: HoverHandler {
        property string label: parent.text
        enabled: parent.truncated || parent.text !== label
        onHoveredChanged: {
            if (hovered) detailHint.target = this
            else if (detailHint.target === this) detailHint.target = null
        }
    }
    Luma.WindowHint {
        id: detailHint
        property var target: null
        property Item dismissedCell: null
        function dismiss() {
            if (target) dismissedCell = target.parent
        }
        // A popup closing under a stationary pointer generates another enter.
        // Wait for the pointer to leave the original cell before rearming it.
        HoverHandler {
            parent: root.contentItem
            enabled: !!detailHint.dismissedCell && !fileMenu.visible
            onPointChanged: {
                const cell = detailHint.dismissedCell
                if (cell && !cell.contains(cell.mapFromItem(null, point.scenePosition)))
                    detailHint.dismissedCell = null
            }
        }
        parent: target?.parent ?? root.contentItem
        appearance: theme
        text: target?.label ?? ""
        lineLimit: Math.max(3, Math.min(10, Math.floor(root.height / 40)))
        visible: !!target && target.parent !== dismissedCell && target.hovered && target.enabled
            && root.active && root.menuAvailable
            && !goPanel.visible && !fileMenu.visible && !listing.moving && !listingScroll.active
    }
    component SortColumnButton: ToolButton {
        id: columnButton
        required property int sortField
        property bool alignRight: false
        readonly property bool sorted: browser.sortIndex === sortField
        readonly property string orderMark: sorted ? (browser.descending ? "↓" : "↑") : ""

        enabled: root.canChangeView
        leftPadding: 0
        rightPadding: 0
        Accessible.name: qsTr("Sort by %1").arg(text)
        Accessible.description: sorted ? (browser.descending ? qsTr("Sorted descending") : qsTr("Sorted ascending")) : ""
        onClicked: browser.sortByColumn(sortField)
        contentItem: Label {
            text: columnButton.text
            // Keep the text edge aligned with its cells when the sort changes.
            leftPadding: columnButton.sorted && columnButton.alignRight ? 16 : 0
            rightPadding: columnButton.sorted && !columnButton.alignRight ? 16 : 0
            Item {
                visible: columnButton.sorted
                anchors.left: columnButton.alignRight ? parent.left : undefined
                anchors.right: columnButton.alignRight ? undefined : parent.right
                anchors.verticalCenter: parent.verticalCenter
                width: 12
                height: 8
                rotation: browser.descending ? 180 : 0
                Repeater {
                    model: 2
                    Rectangle {
                        required property int index
                        x: index ? 5 : 1
                        y: 3
                        width: 6
                        height: 2
                        radius: 1
                        rotation: index ? 40 : -40
                        antialiasing: true
                        color: theme.tokens.colors.text
                    }
                }
            }
            color: columnButton.sorted ? theme.tokens.colors.text : theme.tokens.colors.muted
            font.pixelSize: theme.highContrast ? theme.tokens.font.body : theme.tokens.font.caption
            font.weight: columnButton.sorted ? Font.DemiBold : Font.Normal
            horizontalAlignment: columnButton.alignRight ? Text.AlignRight : Text.AlignLeft
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        background: Rectangle {
            color: columnButton.down || columnButton.hovered ? theme.tokens.colors.header : theme.tokens.colors.transparent
            border.width: columnButton.visualFocus ? 2 : 0
            border.color: theme.tokens.colors.focus
            radius: theme.tokens.radius.tiny
        }
    }
    Menu {
        id: favoriteOrderMenu
        popupType: Popup.Item
        margins: 8
        property string target: ""
        property string openedOrder: ""
        property bool fromRemove: false
        readonly property var order: browser.favoriteOrder
        readonly property int targetIndex: order.indexOf(target)
        readonly property bool current: root.active && !root.chromeBlocked && !listing.Drag.active
            && targetIndex >= 0 && order.join(",") === openedOrder

        function openFor(row) {
            if (visible || order.length < 2 || !root.active || root.chromeBlocked || listing.Drag.active) return
            target = row.favoriteEntry.key
            openedOrder = order.join(",")
            fromRemove = row.removeButton.activeFocus
            if (current) popup(root.contentItem, row.mapToItem(root.contentItem, 0, row.height))
        }
        function move(step) {
            const neighbor = order[targetIndex + step]
            if (current && neighbor) browser.moveFavorite(target, neighbor, step)
        }
        onCurrentChanged: if (visible && !current) close()
        onOpened: root.focusMenuFrom(favoriteOrderMenu, 0, 1)
        onClosed: Qt.callLater(() => {
            if (visible) return
            const key = target
            const remove = fromRemove
            target = ""
            openedOrder = ""
            if (root.active && !root.chromeBlocked && (!root.compactWidth || placesDrawer.opened))
                favoriteList.focusKey(key, remove)
        })
        ContextAction {
            id: favoriteMoveUp
            text: qsTr("Move Up")
            included: true
            keyboardMenu: favoriteOrderMenu
            enabled: favoriteOrderMenu.current && favoriteOrderMenu.targetIndex > 0
            onTriggered: favoriteOrderMenu.move(-1)
        }
        ContextAction {
            id: favoriteMoveDown
            text: qsTr("Move Down")
            included: true
            keyboardMenu: favoriteOrderMenu
            enabled: favoriteOrderMenu.current && favoriteOrderMenu.targetIndex + 1 < favoriteOrderMenu.order.length
            onTriggered: favoriteOrderMenu.move(1)
        }
    }
    Drawer {
        id: placesDrawer
        popupType: Popup.Item
        width: Math.min(232, root.width - 24)
        height: root.height
        interactive: false
        focus: true
        closePolicy: Popup.CloseOnPressOutside
        Shortcut {
            sequence: "Escape"
            enabled: placesDrawer.opened && placesDrawer.activeFocus && !favoriteOrderMenu.visible && !favoriteList.dragKey
            autoRepeat: false
            onActivated: placesDrawer.close()
        }
        Shortcut {
            sequence: "Ctrl+L"
            enabled: placesDrawer.opened && placesDrawer.activeFocus
            autoRepeat: false
            onActivated: root.locate()
        }
        Shortcut {
            sequence: "Ctrl+Shift+G"
            enabled: placesDrawer.opened && placesDrawer.activeFocus
            autoRepeat: false
            onActivated: root.locate(true)
        }
        onOpened: {
            if (favoriteToggle.enabled) favoriteToggle.forceActiveFocus(Qt.TabFocusReason)
            else if (!places.focusLocation(0, 1)) places.forceActiveFocus(Qt.TabFocusReason)
        }
        onClosed: {
            if (favoriteOrderMenu.visible) favoriteOrderMenu.close()
            favoriteList.cancelReorder()
            if (root.finishPopupLocate(placesDrawer)) return
            Qt.callLater(function() {
                if (root.active && !placesDrawer.visible && !actionsMenu.visible && !root.previewVisible && !root.chromeBlocked)
                    root.focusFiles()
            })
        }
        Connections {
            target: browser
            enabled: placesDrawer.visible
            function onPathChanged() { placesDrawer.close() }
        }
    }
    ColumnLayout {
        anchors.fill: parent
        spacing: 0
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: root.shortBrowser ? 28 : root.compactHeight ? 38 : 44
            id: navigationBand
            visible: !chrome.packed
            Layout.leftMargin: chrome.unified ? sidebarSlot.width : 0
            color: chrome.unified || chrome.blended ? theme.tokens.colors.window : theme.tokens.colors.header
            ColumnFade { visible: chrome.meetsColumns && chrome.unified }
            HeaderGroup {
                visible: chrome.navigationOnly && !theme.highContrast
                x: addressToolbar.x + (historySlot.visible ? historySlot.x : up.x) - 3
                width: addressToolbar.x + inlineFilter.x + inlineFilter.width + 3 - x
            }
            HeaderGroup {
                visible: chrome.navigationOnly && viewTools.inlineTools && !theme.highContrast
                x: addressToolbar.x + viewToolsSlot.x - 3
                width: viewToolsSlot.width + 6
            }
            RowLayout {
                id: addressToolbar
                parent: chrome.packed ? headerNavigation : navigationBand
                anchors.fill: parent
                anchors.leftMargin: chrome.packed ? 0 : root.shortBrowser ? 4 : 8
                anchors.rightMargin: anchors.leftMargin
                anchors.topMargin: chrome.packed || root.shortBrowser ? 0 : root.compactHeight ? 4 : 8
                anchors.bottomMargin: anchors.topMargin
                spacing: chrome.packed || root.shortBrowser ? 2 : 4
                Item {
                    id: historySlot
                    visible: !root.shortBrowser && !chrome.unified
                    implicitWidth: 68
                    implicitHeight: 28
                    Row {
                        id: historyPair
                        parent: chrome.unified ? chrome : historySlot
                        x: chrome.splitNavigation ? chrome.leadingWidth + 8
                            : chrome.unified ? chrome.leadingWidth - width - 11 : 0
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: chrome.unified ? 0 : 4
                        visible: !root.shortBrowser
                        HistoryButton { id: back; backwards: true; width: chrome.unified ? chrome.historyWidth : implicitWidth }
                        HistoryButton { id: forward; backwards: false; width: chrome.unified ? chrome.historyWidth : implicitWidth }
                    }
                }
                ToolbarSymbol { glyph: "parent"; id: up; text: "↑"; Accessible.name: qsTr("Parent folder"); onClicked: { Qt.callLater(root.focusFiles); browser.up(); } }
                ToolbarSymbol {
                    id: locationButton
                    visible: chrome.toggleAddress
                    glyph: !chrome.pathOpen ? "location" : "clear"
                    text: !chrome.pathOpen ? qsTr("Edit folder address (Ctrl+L)") : qsTr("Close folder address")
                    onClicked: {
                        if (!chrome.pathOpen) root.focusAddress()
                        else address.dismiss()
                    }
                }
                FolderAddress {
                    id: address
                    Layout.fillWidth: true
                    // Only abbreviate the resting label. Keep the actual path for editing,
                    // copying, drag selection and accessibility.
                    readonly property bool abbreviate: !activeFocus && !edited && !selectedText.length
                        && text === browser.path
                    ToolTip.visible: hovered && abbreviate && browser.locationLabel !== text
                    ToolTip.delay: 700
                    ToolTip.text: text
                    color: abbreviate ? "transparent" : theme.tokens.colors.text
                    Label {
                        visible: address.abbreviate
                        anchors.fill: parent
                        anchors.leftMargin: address.leftPadding
                        anchors.rightMargin: address.rightPadding
                        text: browser.locationLabel
                        textFormat: Text.PlainText
                        elide: Text.ElideMiddle
                        verticalAlignment: Text.AlignVCenter
                        font: address.font
                        color: theme.tokens.colors.text
                        Accessible.ignored: true
                    }
                    leftPadding: 10
                    rightPadding: 10
                    background: Rectangle {
                        radius: theme.tokens.radius.medium
                        color: address.activeFocus ? theme.tokens.colors.surface : theme.tokens.colors.panel
                        border.width: address.activeFocus ? 2 : theme.highContrast ? 1 : 0
                        border.color: address.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                    }
                    visible: !chrome.packed && !chrome.navigationOnly && (!root.shortBrowser || !root.nameFilterOpen)
                    fileBrowser: browser
                    revealEntries: true
                    function dismiss() {
                        browser.cancelAddress()
                        resetDraft()
                        listing.forceActiveFocus()
                        chrome.pathOpen = false
                    }
                    onSubmitted: {
                        listing.forceActiveFocus()
                        chrome.pathOpen = false
                    }
                    Connections {
                        target: browser
                        function onAddressResolved() {
                            if (address.activeFocus) address.submitted()
                        }
                    }
                    Keys.onEscapePressed: dismiss()
                }
                ToolbarSymbol {
                    glyph: "refresh"
                    id: refresh
                    visible: !root.shortBrowser && !chrome.packed
                    text: "↻"
                    Accessible.name: qsTr("Refresh folder")
                    onClicked: browser.refresh()
                }
                Item {
                    id: inlineFilter
                    visible: !chrome.single
                    implicitWidth: nameFilterButton.implicitWidth
                    implicitHeight: nameFilterButton.implicitHeight
                    ToolbarSymbol {
                        glyph: "search"
                        glyphInk: root.nameFilterOpen ? theme.tokens.colors.accent
                            : chrome.headerTabs && !hovered ? chrome.captionInk : theme.tokens.colors.text
                        id: nameFilterButton
                        leftInset: chrome.separateFilter && !theme.highContrast ? Math.max(0, (width - height) / 2) : 0
                        rightInset: leftInset
                        parent: chrome.single ? trailingFilter : inlineFilter
                        anchors.fill: parent
                        // Keep the tab strip in the keyboard path when it moves into the header.
                        Keys.onTabPressed: event => {
                            event.accepted = chrome.headerTabs && tabs.keyboardIndex >= 0
                            if (event.accepted) tabs.focusTab(tabs.keyboardIndex)
                        }
                        enabled: root.canChangeView
                        hoverEnabled: true
                        text: root.nameFilterOpen ? (root.shortBrowser ? "×" : qsTr("Clear Filter"))
                                                  : (root.shortBrowser ? "⌕" : qsTr("Filter"))
                        Accessible.name: root.nameFilterOpen ? qsTr("Clear name filter") : qsTr("Filter folder names")
                        onClicked: root.nameFilterOpen ? root.closeNameFilter(true) : root.openNameFilter()
                    }
                }
                Item {
                    id: inlineTrail
                    // Composite the scrolling path inside its own bounds so a resize
                    // cannot paint a clipped ancestor over the search group.
                    layer.enabled: chrome.tabbedNavigation && visible
                    visible: chrome.navigationOnly
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.leftMargin: 6
                    Layout.rightMargin: 6
                    implicitHeight: 30
                }
                Item {
                    id: viewToolsSlot
                    Layout.leftMargin: chrome.packed ? 10 + chrome.commandSpace : 0
                    visible: viewTools.inlineTools
                    implicitWidth: viewTools.implicitWidth
                    implicitHeight: viewTools.implicitHeight
                }
            }
        }
        Rectangle {
            Layout.fillWidth: true
            id: tabStrip
            visible: !root.shortBrowser && !chrome.headerTabs
            implicitHeight: root.compactHeight ? 32 : 40
            color: theme.tokens.colors.panel
            RowLayout {
                id: tabToolbar
                spacing: chrome.packed || chrome.denseHeader ? 2 : 5
                parent: chrome.headerTabs ? chrome : tabStrip
                anchors.fill: parent
                anchors.topMargin: chrome.headerTabs ? 4 : 0
                anchors.bottomMargin: anchors.topMargin
                anchors.leftMargin: chrome.splitNavigation ? historyPair.x + historyPair.width + 6
                    : chrome.unified ? chrome.leadingWidth + 8 : chrome.headerTabs ? 88 : 8
                anchors.rightMargin: 8 + chrome.searchInset
                Flickable {
                    id: tabs
                    // Delegate widths are clipped to this viewport, so its size must
                    // not depend on their combined contentWidth.
                    readonly property int desiredWidth: chrome.packed ? Math.max(150, Math.min(254, tabButtons.itemAt(0)?.implicitWidth ?? 150))
                        : tabButtons.count > 1 ? Math.floor(root.width * 0.4) : 220
                    Layout.preferredWidth: chrome.headerTabs ? desiredWidth : -1
                    Layout.minimumWidth: chrome.denseHeader ? 144 : chrome.headerTabs ? 150 : 0
                    // Let the tab viewport shrink before pushing commands offscreen.
                    Layout.maximumWidth: chrome.headerTabs ? desiredWidth : Infinity
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    contentWidth: tabRow.implicitWidth
                    contentHeight: height
                    flickableDirection: Flickable.HorizontalFlick
                    boundsBehavior: Flickable.StopAtBounds
                    acceptedButtons: Qt.NoButton
                    clip: true
                    Accessible.role: Accessible.PageTabList
                    Accessible.name: qsTr("Folder tabs")
                    readonly property bool _lumaReportsAccessibleSelection: true
                    readonly property int selectedIndex: browser.activeTab
                    readonly property int selectedIdentity: browser.activeTabId
                    readonly property Item focusedTab: root.activeFocusItem && root.activeFocusItem.parent === tabRow
                        ? root.activeFocusItem : null
                    readonly property int keyboardIndex: focusedTab ? focusedTab.index : selectedIndex
                    readonly property real endX: Math.max(0, contentWidth - width)
                    readonly property string tabDragFormat: "application/x-luma-folder-tab"
                    readonly property bool canReorder: root.active && !root.chromeBlocked && !root.previewVisible
                        && !listing.Drag.active && tabButtons.count > 1
                    property int draggedTab: 0
                    property real dragX: -1
                    readonly property bool reordering: draggedTab !== 0 && dragX >= 0
                    readonly property int insertionIndex: reordering ? insertionAt(dragX, contentX) : -1

                    Drag.source: tabDragSource
                    Drag.dragType: Drag.Automatic
                    Drag.supportedActions: Qt.MoveAction
                    Drag.onDragFinished: {
                        draggedTab = 0
                        dragX = -1
                        Drag.active = false
                    }

                    function reveal(button) {
                        if (!button) return
                        cancelFlick()
                        const nextX = button.x < contentX ? button.x : Math.max(contentX, button.x + button.width - width)
                        contentX = Math.max(0, Math.min(nextX, endX))
                    }
                    function revealCurrent() {
                        reveal(focusedTab || tabButtons.itemAt(selectedIndex))
                    }
                    function focusTab(index) {
                        const button = tabButtons.itemAt(index)
                        if (button) button.forceActiveFocus(Qt.TabFocusReason)
                    }
                    function activateTab(index) {
                        if (index < 0 || !root.active || root.chromeBlocked || root.previewVisible) return
                        if (root.shortBrowser) root.focusFiles()
                        else focusTab(index)
                        browser.switchTab(index)
                    }
                    function selectionChanged() {
                        if (focusedTab) focusTab(selectedIndex)
                        revealCurrent()
                    }
                    function moveFocused(button, distance) {
                        if (!canReorder || Drag.active) return
                        const destination = button.index + distance
                        if (!tabButtons.itemAt(destination)) return
                        const next = tabButtons.itemAt(distance < 0 ? destination : destination + 1)
                        if (browser.moveTabBefore(button.tabEntry.id, next ? next.tabEntry.id : 0))
                            Qt.callLater(reveal, button)
                    }
                    function insertionAt(x, offset) {
                        for (let index = 0; index < tabButtons.count; ++index) {
                            const button = tabButtons.itemAt(index)
                            if (button && x + offset < button.x + button.width / 2) return index
                        }
                        return tabButtons.count
                    }
                    function insertionX() {
                        const button = tabButtons.itemAt(insertionIndex)
                        return (button ? button.x - tabRow.spacing / 2 : tabRow.implicitWidth) - contentX
                    }
                    function startReorder(button) {
                        if (!canReorder || Drag.active) return
                        cancelFlick()
                        draggedTab = button.tabEntry.id
                        Drag.mimeData = ({ [tabDragFormat]: "tab" })
                        Drag.active = true
                    }
                    function acceptsReorder(drag) {
                        return canReorder && draggedTab !== 0 && drag.source === tabDragSource
                    }
                    function trackReorder(drag) {
                        if (!acceptsReorder(drag)) {
                            drag.accepted = false
                            dragX = -1
                            return
                        }
                        dragX = drag.x
                        drag.accept(Qt.MoveAction)
                    }
                    onCanReorderChanged: if (!canReorder) {
                        draggedTab = 0
                        dragX = -1
                    }
                    onSelectedIdentityChanged: Qt.callLater(selectionChanged)
                    onContentWidthChanged: Qt.callLater(revealCurrent)
                    onWidthChanged: Qt.callLater(revealCurrent)

                    Item { id: tabDragSource }
                    DropArea {
                        parent: tabs
                        z: 2
                        anchors.fill: parent
                        keys: [tabs.tabDragFormat]
                        onEntered: drag => tabs.trackReorder(drag)
                        onPositionChanged: drag => tabs.trackReorder(drag)
                        onExited: tabs.dragX = -1
                        onDropped: drop => {
                            if (!tabs.acceptsReorder(drop)) {
                                drop.accepted = false
                                return
                            }
                            const next = tabButtons.itemAt(tabs.insertionAt(drop.x, tabs.contentX))
                            browser.moveTabBefore(tabs.draggedTab, next ? next.tabEntry.id : 0)
                            tabs.dragX = -1
                            drop.accept(Qt.MoveAction)
                        }
                    }
                    Rectangle {
                        parent: tabs
                        z: 3
                        width: 3
                        height: tabs.height
                        visible: tabs.reordering
                        x: Math.max(0, Math.min(tabs.insertionX() - width / 2, tabs.width - width))
                        color: theme.tokens.colors.focus
                    }
                    Timer {
                        interval: 25
                        repeat: true
                        readonly property int direction: tabs.dragX < 24 && tabs.contentX > 0 ? -1
                            : tabs.dragX > tabs.width - 24 && tabs.contentX < tabs.endX ? 1 : 0
                        running: tabs.reordering && direction !== 0
                        onTriggered: tabs.contentX = Math.max(0, Math.min(tabs.endX, tabs.contentX + 12 * direction))
                    }
                    FileSelectionEvents {
                        id: tabSelectionEvents
                        fileBrowser: browser
                        view: tabs
                        publishAllowed: root.active
                    }
                    WheelHandler {
                        target: null
                        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                        onWheel: event => {
                            if (!tabs.endX || event.pixelDelta.x || event.angleDelta.x) {
                                event.accepted = false
                                return
                            }
                            const delta = event.pixelDelta.y
                                || event.angleDelta.y / 120 * Qt.styleHints.wheelScrollLines * tabs.height
                            if (delta) {
                                tabs.cancelFlick()
                                tabs.contentX = Math.max(0, Math.min(tabs.contentX - delta, tabs.endX))
                            } else {
                                event.accepted = false
                            }
                        }
                    }
                    Rectangle {
                        id: tabTrack
                        visible: chrome.headerTabs && tabButtons.count > 1 && !theme.highContrast
                        anchors.verticalCenter: tabRow.verticalCenter
                        // Keep both end caps visible while the tabs scroll.
                        x: tabs.contentX
                        width: Math.min(tabs.width, tabRow.width)
                        height: tabRow.height - 4
                        radius: height / 2
                        color: theme.scheme === "dark" ? "#40000000" : "#220c1931"
                        border.color: theme.scheme === "dark" ? "#18ffffff" : "#0c0c1931"
                    }
                    Row {
                        id: tabRow
                        y: Math.max(0, Math.floor((tabs.height - height) / 2))
                        spacing: 4
                        Repeater {
                            id: tabButtons
                            model: browser.tabModel
                            Button {
                                id: tabButton
                                required property int index
                                required property var tabEntry
                                objectName: "file-tab-" + index
                                property bool selectionEventsReady: false
                                readonly property bool selected: tabs.selectedIdentity === tabEntry.id
                                readonly property string dropMode: tabDrop.showingTarget ? tabDrop.mode : ""
                                readonly property bool grouped: chrome.headerTabs && tabButtons.count > 1
                                readonly property bool folderHeading: chrome.headerTabs && tabButtons.count === 1
                                readonly property bool movableHeading: folderHeading && !chrome.modalBlocked
                                    && !tabMenu.visible && !tabs.Drag.active && !listing.Drag.active
                                    && (root.visibility === Window.Windowed || root.visibility === Window.Maximized)
                                onDoubleClicked: if (movableHeading) chrome.doubleClickTitleBar()
                                readonly property bool accented: grouped && selected && theme.highContrast
                                readonly property color tabInk: accented ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                readonly property alias closeControl: tabClose
                                // Two tabs still fit when Reopen takes a slot next to the picker.
                                readonly property int minimumTabWidth: chrome.unified && tabButtons.count === 2 ? 96 : 112
                                width: grouped
                                    ? Math.min(tabs.width, 220, Math.max(minimumTabWidth,
                                        Math.floor((tabs.width + tabRow.spacing) / tabButtons.count) - tabRow.spacing))
                                    : Math.min(tabs.width, 220, Math.max(100, implicitWidth))
                                height: root.compactHeight && !chrome.headerTabs ? 28 : 36
                                text: tabEntry.title
                                checked: selected
                                background: Rectangle {
                                    anchors.fill: parent
                                    anchors.margins: tabTrack.visible ? 3 : 2
                                    anchors.topMargin: tabTrack.visible ? 4 : 2
                                    anchors.bottomMargin: anchors.topMargin
                                    radius: tabTrack.visible ? height / 2 : theme.tokens.radius.medium
                                    // Keep the selection inside the scrolling tab viewport.
                                    // Use a solid rounded face so removed tabs leave no
                                    // gradient behind when the strip shrinks.
                                    Rectangle {
                                        visible: tabTrack.visible && tabButton.selected && !tabButton.visualFocus
                                        anchors.fill: parent
                                        radius: height / 2
                                        color: theme.scheme === "dark" ? "#60000000" : "#250c1931"
                                        opacity: 0.55 + 0.45 * chrome.emphasis
                                        Rectangle {
                                            anchors.fill: parent
                                            anchors.bottomMargin: 1
                                            radius: height / 2
                                            color: theme.scheme === "dark" ? "#474b56" : "#fcfdff"
                                            border.color: theme.scheme === "dark" ? "#26ffffff" : "white"
                                        }
                                    }
                                    color: tabButton.accented ? theme.tokens.colors.accent
                                        : tabTrack.visible && !tabButton.visualFocus
                                        ? (!tabButton.selected && tabHover.hovered
                                            ? (theme.scheme === "dark" ? "#12ffffff" : "#30ffffff") : "transparent")
                                        : chrome.headerTabs && tabButtons.count === 1 && !tabButton.hovered ? "transparent"
                                        : tabButton.selected ? theme.tokens.colors.surface
                                        : tabButton.hovered ? theme.tokens.colors.sidebar : "transparent"
                                    border.width: tabButton.visualFocus ? 2 : theme.highContrast ? 1 : 0
                                    border.color: tabButton.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                                }
                                checkable: true
                                autoExclusive: true
                                focusPolicy: tabs.keyboardIndex === index ? Qt.StrongFocus : Qt.ClickFocus
                                Accessible.role: Accessible.PageTab
                                Accessible.name: tabEntry.accessible_name
                                Accessible.description: tabEntry.path
                                Accessible.focusable: true
                                Accessible.selectable: true
                                Accessible.selected: selected
                                Accessible.onSelectedChanged: if (selectionEventsReady && root.active)
                                    tabSelectionEvents.queue(tabButton, selected)
                                Accessible.onPressAction: tabs.activateTab(index)
                                Component.onCompleted: selectionEventsReady = true
                                onClicked: tabs.activateTab(index)
                                onActiveFocusChanged: if (activeFocus) tabs.reveal(tabButton)
                                Keys.onBacktabPressed: event => {
                                    event.accepted = chrome.headerTabs
                                    if (event.accepted) nameFilterButton.forceActiveFocus(Qt.BacktabFocusReason)
                                }
                                Keys.onLeftPressed: event => {
                                    if (event.modifiers === (Qt.ControlModifier | Qt.ShiftModifier))
                                        tabs.moveFocused(tabButton, -1)
                                    else tabs.focusTab(index - 1)
                                }
                                Keys.onRightPressed: event => {
                                    if (event.modifiers === (Qt.ControlModifier | Qt.ShiftModifier))
                                        tabs.moveFocused(tabButton, 1)
                                    else tabs.focusTab(index + 1)
                                }
                                Keys.onPressed: event => {
                                    if (event.key === Qt.Key_Menu
                                            || (event.key === Qt.Key_F10 && event.modifiers === Qt.ShiftModifier)) {
                                        if (!event.isAutoRepeat) tabContext.openFor(tabEntry.id, tabButton)
                                        event.accepted = true
                                        return
                                    }
                                    if (event.key !== Qt.Key_Home && event.key !== Qt.Key_End) return
                                    event.accepted = true
                                    tabs.focusTab(event.key === Qt.Key_Home ? 0 : tabButtons.count - 1)
                                }
                                Keys.onReturnPressed: tabs.activateTab(index)
                                Keys.onEnterPressed: tabs.activateTab(index)
                                contentItem: Label {
                                    readonly property bool folderTitle: tabButton.folderHeading
                                    // Reserve both sides even when the pointer leaves so titles stay centred.
                                    leftPadding: folderTitle ? 26 : tabButton.grouped ? 18 : 0
                                    rightPadding: tabButton.grouped ? 18 : 0
                                    Image {
                                        visible: parent.folderTitle
                                        opacity: theme.highContrast ? 1 : 0.52 + 0.48 * chrome.emphasis
                                        anchors.left: parent.left
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: 20
                                        height: width
                                        source: visible ? "../ui/icons/folder.png" : ""
                                        mipmap: true
                                        Accessible.ignored: true
                                        Loader {
                                            active: parent.visible && browser.crumbModel.currentSymbol.length > 0
                                            anchors.centerIn: parent
                                            anchors.verticalCenterOffset: 2
                                            sourceComponent: PlaceSymbol {
                                                location: browser.crumbModel.currentSymbol
                                                scale: 0.62
                                                ink: "#002d57"
                                            }
                                        }
                                        Shapes.Shape {
                                            visible: tabEntry.home
                                            anchors.fill: parent
                                            Accessible.ignored: true
                                            Shapes.ShapePath {
                                                strokeColor: "transparent"
                                                fillColor: theme.highContrast ? "#002d57" : "#bc07548b"
                                                PathSvg { path: "M5 12 L10 7.5 L15 12 H13.5 V15.5 H11 V12.5 H9 V15.5 H6.5 V12 Z" }
                                            }
                                        }
                                    }
                                    text: tabEntry.home
                                        ? qsTr("Home") : tabButton.text
                                    font.weight: chrome.headerTabs && tabButton.selected ? Font.DemiBold : Font.Normal
                                    font.pixelSize: folderTitle ? 15 : tabButton.font.pixelSize
                                    verticalAlignment: Text.AlignVCenter
                                    textFormat: Text.PlainText
                                    color: folderTitle ? chrome.captionInk : tabButton.tabInk
                                    horizontalAlignment: folderTitle ? Text.AlignLeft : Text.AlignHCenter
                                    elide: Text.ElideMiddle
                                }
                                HoverHandler {
                                    id: tabHover
                                    blocking: false
                                    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                                }
                                ToolbarSymbol {
                                    id: tabClose
                                    anchors.left: parent.left
                                    anchors.leftMargin: 6
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: 20
                                    height: 20
                                    glyph: theme.highContrast ? "closeTab" : "inlineCloseTab"
                                    glyphInk: tabButton.tabInk
                                    text: qsTr("Close %1").arg(tabEntry.home ? qsTr("Home") : tabEntry.title)
                                    focusPolicy: Qt.NoFocus
                                    visible: tabButton.grouped && (tabHover.hovered || pressed)
                                        && tabs.canReorder && !tabs.Drag.active && !tabContext.visible && !tabMenu.visible
                                    background: Rectangle {
                                        radius: 6
                                        color: tabButton.tabInk
                                        opacity: tabClose.down ? 0.22 : tabClose.hovered ? 0.12 : 0
                                    }
                                    onClicked: tabButton.closeThisTab()
                                }
                                function closeThisTab() {
                                    const restoreFocus = tabButton.activeFocus
                                    if (browser.closeTabById(tabButton.tabEntry.id) && restoreFocus)
                                        tabs.focusTab(browser.activeTab)
                                }
                                Label {
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    anchors.margins: 3
                                    visible: tabButton.dropMode === "move"
                                    text: "Move"
                                    font.pixelSize: theme.tokens.font.caption
                                    color: theme.tokens.colors.text
                                    background: Rectangle { color: theme.tokens.colors.surface }
                                }
                                Rectangle {
                                    anchors.fill: parent
                                    visible: tabButton.dropMode.length > 0
                                    color: "transparent"
                                    border.color: theme.tokens.colors.focus
                                    border.width: 2
                                    radius: 3
                                }
                                FileDropArea {
                                    id: tabDrop
                                    anchors.fill: parent
                                    destinationKind: "tab"
                                    destinationIndex: tabButton.tabEntry.id
                                }
                                TapHandler {
                                    acceptedButtons: Qt.RightButton
                                    enabled: tabs.canReorder && !tabs.Drag.active
                                    onTapped: tabContext.openFor(tabButton.tabEntry.id, tabButton)
                                }
                                TapHandler {
                                    acceptedButtons: Qt.MiddleButton
                                    acceptedModifiers: Qt.NoModifier
                                    enabled: tabs.canReorder && !tabs.Drag.active && !tabContext.visible && !tabMenu.visible
                                    onTapped: tabButton.closeThisTab()
                                }
                                // A single folder heading belongs to the title bar. Multiple
                                // tabs retain their horizontal reorder gesture below.
                                DragHandler {
                                    target: null
                                    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                                    acceptedModifiers: Qt.NoModifier
                                    enabled: tabButton.movableHeading
                                    onActiveChanged: if (active) root.startSystemMove()
                                }
                                DragHandler {
                                    target: null
                                    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                                    acceptedModifiers: Qt.NoModifier
                                    yAxis.enabled: false
                                    enabled: tabs.canReorder && !tabClose.pressed
                                    onActiveChanged: if (active) tabs.startReorder(tabButton)
                                }
                                Luma.WindowHint {
                                    appearance: theme
                                    visible: !goPanel.visible && tabButton.hovered && !tabClose.hovered && !tabs.Drag.active
                                    delay: 650
                                    text: tabEntry.location + (tabButtons.count > 1 ? "\nDrag to reorder · Ctrl+Shift+←/→" : "")
                                }
                            }
                        }
                    }
                }
                Item {
                    id: titleSpace
                    visible: chrome.headerTabs
                    Layout.fillWidth: true
                    Layout.minimumWidth: 96
                }
                Item {
                    id: headerNavigation
                    Layout.rightMargin: 8 + chrome.taskGap
                    visible: chrome.packed
                    implicitWidth: addressToolbar.implicitWidth
                    implicitHeight: 28
                }
                Item {
                    id: restoreSlot
                    visible: browser.hasClosedTabs
                    implicitWidth: chrome.packed ? chrome.taskWidth : reopenTabButton.implicitWidth
                    implicitHeight: reopenTabButton.implicitHeight
                    ToolbarSymbol {
                        id: reopenTabButton
                        glyph: "restoreTab"
                        anchors.fill: parent
                        text: "↶"
                        visible: browser.hasClosedTabs
                        enabled: root.canReopenTab
                        Accessible.name: qsTr("Reopen closed tab")
                        hintText: qsTr("Reopen Closed Tab (Ctrl+Shift+T)")
                        onClicked: root.reopenTab(true)
                    }
                }
                ToolbarSymbol {
                    id: tabPicker
                    glyph: "tabs"
                    parent: root.shortBrowser ? addressToolbar : tabToolbar
                    visible: tabButtons.count > 1
                    text: qsTr("Tabs")
                    Accessible.name: qsTr("Show folder tabs")
                    function openTabs(search) {
                        if (!root.active || !root.canChangeView || listing.Drag.active || tabs.Drag.active) return
                        if (tabMenu.opened) {
                            if (search) tabSearch.forceActiveFocus(Qt.ShortcutFocusReason)
                            return
                        }
                        tabMenu.focusSearch = search
                        tabPicker.forceActiveFocus(Qt.OtherFocusReason)
                        tabMenu.open()
                    }
                    onClicked: openTabs(false)

                    FileActionMenu {
                        id: tabMenu
                        // Moving across results must not interrupt typing.
                        followPointer: !tabSearch.activeFocus
                        popupType: Popup.Item
                        x: tabPicker.width - width
                        y: tabPicker.height
                        margins: 8
                        width: Math.min(416, root.width - 16)
                        topPadding: padding + tabSearch.implicitHeight + 4
                        readonly property real heightLimit: Math.min(360, root.contentItem.height - 8
                            - (root.shortBrowser ? 0 : tabPicker.mapToItem(root.contentItem, 0, tabPicker.height).y))
                        height: {
                            const inset = topPadding + bottomPadding
                            const row = count ? itemAt(0)?.implicitHeight : 0
                            // Avoid a clipped first row when revealing a checked tab near the bottom.
                            if (row && heightLimit >= inset + row)
                                return inset + Math.min(count, Math.floor((heightLimit - inset) / row)) * row
                            return Math.min(heightLimit, Math.max(implicitHeight, inset + tabSearchEmpty.height))
                        }
                        property int requestedTab: 0
                        property int requestedContextTab: 0
                        property bool focusSearch: false
                        readonly property string query: tabSearch.text.trim().toLowerCase()
                        readonly property var matches: !visible ? [] : query.length
                            ? browser.tabs.filter(entry => entry.path.toLowerCase().includes(query)) : browser.tabs

                        function focusEntry(index) {
                            const entry = itemAt(index)
                            if (!entry) return
                            currentIndex = index
                            contentItem.positionViewAtIndex(index, ListView.Contain)
                            entry.forceActiveFocus(Qt.TabFocusReason)
                        }
                        function finish() {
                            if (visible) return
                            if (requestedContextTab) {
                                const target = requestedContextTab
                                requestedContextTab = 0
                                tabContext.openFor(target, tabPicker)
                                return
                            }
                            const index = browser.tabs.findIndex(entry => entry.id === requestedTab)
                            requestedTab = 0
                            tabs.activateTab(index)
                        }
                        function openContext(identity) {
                            if (!opened || !root.active || listing.Drag.active || tabs.Drag.active) return
                            requestedContextTab = identity
                            close()
                        }
                        function choose(identity) {
                            if (!opened || !root.active || !identity) return
                            requestedTab = identity
                            close()
                        }
                        onAboutToShow: {
                            requestedTab = 0
                            requestedContextTab = 0
                            tabSearch.clear()
                        }
                        onOpened: {
                            if (focusSearch) tabSearch.forceActiveFocus(Qt.ShortcutFocusReason)
                            else focusEntry(browser.activeTab)
                        }
                        onClosed: Qt.callLater(finish)

                        Connections {
                            target: browser
                            enabled: tabMenu.visible
                            function onPathChanged() {
                                tabMenu.requestedTab = 0
                                tabMenu.requestedContextTab = 0
                                tabMenu.close()
                            }
                        }
                        Instantiator {
                            model: tabMenu.matches
                            onObjectAdded: (index, item) => tabMenu.insertItem(index, item)
                            onObjectRemoved: (index, item) => tabMenu.removeItem(item)
                            delegate: MenuItem {
                                id: menuTab
                                required property int index
                                required property var modelData
                                readonly property var tabEntry: modelData
                                text: tabEntry.accessible_name
                                checkable: true
                                autoExclusive: true
                                checked: tabEntry.id === tabs.selectedIdentity
                                // Layout changes from keyboard scrolling do not transfer focus to the mouse.
                                hoverEnabled: false
                                horizontalPadding: 8
                                verticalPadding: root.shortBrowser ? 2 : 4
                                readonly property bool selectedRow: highlighted || down
                                readonly property color foreground: selectedRow ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                Accessible.name: text
                                Accessible.description: tabEntry.path
                                onTriggered: if (tabMenu.opened && root.active) tabMenu.requestedTab = tabEntry.id
                                Keys.onPressed: event => {
                                    let next
                                    switch (event.key) {
                                    case Qt.Key_Home: next = 0; break
                                    case Qt.Key_End: next = tabMenu.count - 1; break
                                    case Qt.Key_Up: next = (index + tabMenu.count - 1) % tabMenu.count; break
                                    case Qt.Key_Down: next = (index + 1) % tabMenu.count; break
                                    case Qt.Key_Tab:
                                    case Qt.Key_Backtab:
                                        tabSearch.forceActiveFocus(Qt.TabFocusReason)
                                        event.accepted = true
                                        return
                                    case Qt.Key_Menu:
                                    case Qt.Key_F10:
                                        if (event.key === Qt.Key_F10 && event.modifiers !== Qt.ShiftModifier) return
                                        if (!event.isAutoRepeat) tabMenu.openContext(tabEntry.id)
                                        event.accepted = true
                                        return
                                    default: return
                                    }
                                    event.accepted = true
                                    tabMenu.focusEntry(next)
                                }
                                TapHandler {
                                    acceptedButtons: Qt.RightButton
                                    onTapped: tabMenu.openContext(menuTab.tabEntry.id)
                                }
                                background: ActionRowFill { entry: menuTab }
                                contentItem: RowLayout {
                                    spacing: 7
                                    Item { Layout.preferredHeight: root.shortBrowser ? 20 : 36; Layout.preferredWidth: menuTab.indicator.width }
                                    Image {
                                        source: "../ui/icons/folder.png"
                                        Layout.preferredWidth: root.shortBrowser ? 16 : 24
                                        Layout.preferredHeight: Layout.preferredWidth
                                        mipmap: true
                                        Accessible.ignored: true
                                    }
                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: 1
                                        Label {
                                            Layout.fillWidth: true
                                            text: menuTab.text
                                            textFormat: Text.PlainText
                                            color: menuTab.foreground
                                            font.weight: menuTab.checked ? Font.DemiBold : Font.Normal
                                            elide: Text.ElideMiddle
                                        }
                                        Label {
                                            visible: !root.shortBrowser
                                            Layout.fillWidth: true
                                            text: menuTab.tabEntry.path
                                            textFormat: Text.PlainText
                                            color: menuTab.selectedRow ? menuTab.foreground : theme.tokens.colors.muted
                                            font.pixelSize: theme.tokens.font.caption
                                            elide: Text.ElideMiddle
                                        }
                                    }
                                }
                                indicator: Label {
                                    x: menuTab.mirrored ? menuTab.width - width - menuTab.rightPadding : menuTab.leftPadding
                                    y: menuTab.topPadding
                                    width: 14
                                    height: menuTab.availableHeight
                                    text: "✓"
                                    color: menuTab.foreground
                                    visible: menuTab.checked
                                    verticalAlignment: Text.AlignVCenter
                                    Accessible.ignored: true
                                }
                            }
                        }
                    }
                    TextField {
                        id: tabSearch
                        leftPadding: 30
                        rightPadding: 10
                        topPadding: 6
                        bottomPadding: 6
                        background: Rectangle {
                            radius: theme.tokens.radius.control
                            color: theme.tokens.colors.surface
                            border.width: tabSearch.activeFocus ? 2 : 1
                            border.color: tabSearch.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                            Rectangle {
                                x: 10
                                y: Math.round((parent.height - height) / 2) - 1
                                width: 10; height: 10; radius: 5
                                color: "transparent"
                                border.color: theme.tokens.colors.muted
                                border.width: 1.5
                                Rectangle {
                                    x: 8; y: 8; width: 6; height: 2; radius: 1
                                    color: parent.border.color
                                    transformOrigin: Item.Left
                                    rotation: 45
                                }
                            }
                        }
                        parent: tabMenu.contentItem.parent
                        x: tabMenu.contentItem.x
                        y: tabMenu.contentItem.y - height - 4
                        width: tabMenu.contentItem.width
                        z: 1
                        visible: tabMenu.visible
                        placeholderText: qsTr("Search tabs")
                        Accessible.name: placeholderText
                        Keys.onPressed: event => {
                            if (inputMethodComposing) return
                            switch (event.key) {
                            case Qt.Key_Up:
                                tabMenu.focusEntry(tabMenu.count - 1)
                                break
                            case Qt.Key_Down:
                            case Qt.Key_Tab:
                                tabMenu.focusEntry(0)
                                break
                            case Qt.Key_Return:
                            case Qt.Key_Enter:
                                if (!event.isAutoRepeat && tabMenu.count) tabMenu.choose(tabMenu.itemAt(0).tabEntry.id)
                                break
                            case Qt.Key_Escape:
                                tabMenu.close()
                                break
                            default: return
                            }
                            event.accepted = true
                        }
                    }
                    Label {
                        id: tabSearchEmpty
                        parent: tabMenu.contentItem.parent
                        x: tabMenu.contentItem.x + 6
                        y: tabMenu.contentItem.y
                        height: implicitHeight + 4
                        visible: tabMenu.visible && !tabMenu.matches.length
                        text: qsTr("No matching tabs")
                    }
                }
                // Keep New and Close anchored to the trailing commands as
                // the tab picker appears or disappears on their left.
                ToolbarSymbol {
                    id: newTab
                    visible: !chrome.packed
                    glyph: "addTab"
                    text: "+"
                    Accessible.name: qsTr("New Tab")
                    hintText: Accessible.name + " (Ctrl+T)"
                    onClicked: browser.newTab()
                }
                ToolbarSymbol {
                    id: closeTab
                    visible: !chrome.packed
                    glyph: "closeTab"
                    text: "×"
                    Accessible.name: root.closeCommandLabel
                    hintText: Accessible.name + " (Ctrl+W)"
                    onClicked: root.closeCurrentTab()
                }
                ToolbarSymbol {
                    id: windowButton
                    Layout.rightMargin: chrome.denseHeader ? 10 : taskToolbar.inlineActions ? 7 : 0
                    glyph: "window"
                    visible: !root.compactWidth && !chrome.packed
                    action: newWindowAction
                }
                Item {
                    id: inlineTaskSlot
                    visible: taskToolbar.inlineActions
                    implicitWidth: taskToolbar.implicitWidth
                    implicitHeight: taskToolbar.implicitHeight
                }
            }
        }
        Item {
            id: taskSlot
            Layout.fillWidth: true
            implicitHeight: taskToolbar.implicitHeight
            visible: !root.shortBrowser && !taskToolbar.inlineActions
        }
        RowLayout {
            id: taskToolbar
            // Keep the compact slot in place across repeated resizes.
            readonly property bool inlineActions: chrome.unified || chrome.mediumHeader
            parent: inlineActions ? inlineTaskSlot : taskSlot
            anchors.fill: parent
            anchors.leftMargin: root.compactWidth || inlineActions ? 0 : 8
            anchors.rightMargin: anchors.leftMargin
            // Pool the five two-pixel gaps between file actions and task controls.
            spacing: inlineActions ? 0 : 2
            visible: !root.shortBrowser
            Item {
                id: placesSlot
                visible: root.compactWidth
                implicitWidth: placesButton.implicitWidth
                implicitHeight: placesButton.implicitHeight
                ToolButton {
                    id: placesButton
                    parent: root.shortBrowser ? addressToolbar : placesSlot
                    anchors.fill: parent === placesSlot ? placesSlot : undefined
                    visible: root.compactWidth
                    text: "Places"
                    onClicked: placesDrawer.open()
                }
            }
            ToolbarSymbol { glyph: "folder"; id: newFolderTask; visible: !root.compactWidth; action: newFolderAction }
            Item {
                id: fileActionsSlot
                implicitWidth: actionsButton.implicitWidth
                implicitHeight: actionsButton.implicitHeight
            }
            ToolbarSymbol {
                glyph: "more"
                id: actionsButton
                // Let the popup borrow focus from the list on pointer activation.
                // Tab users still return to this button when the popup closes.
                focusPolicy: Qt.TabFocus
                parent: root.shortBrowser ? addressToolbar : fileActionsSlot
                anchors.fill: parent === fileActionsSlot ? fileActionsSlot : undefined
                text: qsTr("Actions ▾")
                Accessible.name: qsTr("File actions")
                HoverHandler { id: actionsPointer }
                Keys.onPressed: event => {
                    if ((event.modifiers & ~Qt.KeypadModifier) !== Qt.NoModifier
                            || (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter
                                && event.key !== Qt.Key_Down)) return
                    event.accepted = true
                    if (!event.isAutoRepeat) clicked()
                }
                onClicked: {
                    // A tall menu can cover its own button. Its first hover
                    // at the click position must leave keyboard focus intact.
                    actionsMenu.lastPointerPosition = actionsPointer.point.scenePosition
                    actionsMenu.open()
                }
                FileActionMenu {
                    id: actionsMenu
                    popupType: Popup.Item
                    y: actionsButton.height
                    margins: 8
                    width: Math.min(256, root.width - 16)
                    height: Math.min(implicitHeight, root.contentItem.height - 16)
                    onAvailableHeightChanged: Qt.callLater(revealCurrent)
                    property bool returnFocusToList: false
                    property bool openTrashOnClose: false
                    property int historyDirection: 0
                    property int directoryGeneration: -1
                    onAboutToShow: directoryGeneration = browser.generation
                    function revealCurrent() { root.revealMenuItem(actionsMenu) }
                    onOpened: root.focusMenuFrom(actionsMenu, 0, 1)
                    onClosed: {
                        Qt.callLater(function() {
                            if (!actionsMenu.visible) actionsTerminal.cancelActivation()
                        })
                        const restoreList = returnFocusToList
                        returnFocusToList = false
                        const direction = historyDirection
                        historyDirection = 0
                        if (openTrashOnClose) {
                            openTrashOnClose = false
                            Qt.callLater(trashBrowser.open)
                            return
                        }
                        if (direction) {
                            Qt.callLater(navigationHistory.openFor, direction < 0, up)
                            return
                        }
                        if (root.finishPopupLocate(actionsMenu) || !restoreList) return
                        Qt.callLater(function() {
                            if (root.active && !root.compactWidth && !root.chromeBlocked)
                                root.focusFiles()
                        })
                    }
                    Shortcut {
                        sequence: "Ctrl+L"
                        enabled: actionsMenu.opened && actionsMenu.activeFocus
                        autoRepeat: false
                        onActivated: root.locate()
                    }
                    Shortcut {
                        sequence: "Ctrl+Shift+G"
                        enabled: actionsMenu.opened && actionsMenu.activeFocus
                        autoRepeat: false
                        onActivated: root.locate(true)
                    }
                    CompactActionItem { objectName: "newFolderTask"; included: root.compactWidth; command: newFolderAction }
                    CompactActionItem { objectName: "openWithFiles"; command: openWithAction }
                    CompactActionItem { objectName: "shortQueue"; included: root.shortBrowser; command: queueAction }
                    CompactMenuItem { included: root.shortBrowser; hint: "Ctrl+T"; text: qsTr("New Tab"); onTriggered: browser.newTab() }
                    CompactMenuItem {
                        objectName: "duplicateCurrentTab"
                        included: root.shortBrowser
                        enabled: browser.canAddTab
                        text: qsTr("Duplicate Tab")
                        onTriggered: browser.duplicateTab(browser.activeTabId)
                    }
                    CompactMenuItem { included: root.shortBrowser; hint: "Ctrl+W"; text: root.closeCommandLabel; onTriggered: root.closeCurrentTab() }
                    CompactMenuItem { included: root.shortBrowser && root.canReopenTab; text: qsTr("Reopen Closed Tab"); onTriggered: root.reopenTab(false) }
                    MenuSeparator {}
                    CompactActionItem { objectName: "copyFiles"; command: copyFilesAction }
                    CompactActionItem { objectName: "cutFiles"; command: cutFilesAction }
                    CompactActionItem { objectName: "pasteFiles"; command: pasteFilesAction }
                    CompactActionItem { objectName: "duplicateFiles"; command: duplicateAction }
                    CompactActionItem { objectName: "fileProperties"; command: propertiesAction }
                    CompactActionItem { objectName: "showOriginal"; included: browser.canShowOriginal; command: showOriginalAction }
                    MenuSeparator {}
                    CompactActionItem { objectName: "copyTask"; command: copyAction }
                    CompactActionItem { objectName: "moveTask"; command: moveAction }
                    CompactActionItem { objectName: "renameTask"; command: renameAction }
                    CompactActionItem { objectName: "trashTask"; command: trashAction }
                    CompactActionItem { objectName: "openTrash"; command: browseTrashAction }
                    MenuSeparator { visible: root.compactWidth; height: visible ? implicitHeight : 0 }
                    CompactActionItem { objectName: "undoTask"; included: root.compactWidth; command: undoAction }
                    CompactActionItem { objectName: "taskHistory"; included: root.compactWidth; command: historyAction }
                    MenuSeparator { visible: root.shortBrowser || chrome.packed; height: visible ? implicitHeight : 0 }
                    CompactMenuItem { objectName: "refresh"; hint: "Ctrl+R"; included: root.shortBrowser || chrome.packed; text: qsTr("Refresh"); onTriggered: browser.refresh() }
                    CompactMenuItem { included: root.shortBrowser; enabled: browser.canBack; text: qsTr("Back"); onTriggered: browser.back() }
                    CompactMenuItem { included: root.shortBrowser; enabled: browser.canForward; text: qsTr("Forward"); onTriggered: browser.forward() }
                    CompactMenuItem {
                        objectName: "backHistory"
                        included: root.shortBrowser; enabled: browser.canBack; text: qsTr("Back History…")
                        onTriggered: actionsMenu.historyDirection = -1
                    }
                    CompactMenuItem {
                        objectName: "forwardHistory"
                        included: root.shortBrowser; enabled: browser.canForward; text: qsTr("Forward History…")
                        onTriggered: actionsMenu.historyDirection = 1
                    }
                    CompactMenuItem {
                        objectName: "hidden"
                        included: root.shortBrowser || chrome.packed
                        hint: "Ctrl+H"
                        text: browser.showHidden ? qsTr("Hide Hidden Files") : qsTr("Show Hidden Files")
                        onTriggered: browser.setHidden(!browser.showHidden)
                    }
                    MenuSeparator { visible: root.shortBrowser; height: visible ? implicitHeight : 0 }
                    CompactMenuItem { included: root.shortBrowser; text: qsTr("Sort by Name"); onTriggered: browser.setSort(0) }
                    CompactMenuItem { included: root.shortBrowser; text: qsTr("Sort by Size"); onTriggered: browser.setSort(1) }
                    CompactMenuItem { included: root.shortBrowser; text: qsTr("Sort by Modified"); onTriggered: browser.setSort(2) }
                    CompactMenuItem { included: root.shortBrowser; text: qsTr("Sort by Kind"); onTriggered: browser.setSort(3) }
                    CompactMenuItem { included: root.shortBrowser; text: browser.descending ? qsTr("Ascending Order") : qsTr("Descending Order"); onTriggered: browser.setDescending(!browser.descending) }
                    CompactMenuItem {
                        objectName: "filesViewMode"
                        included: root.compactWidth
                        enabled: root.canChangeView
                        text: fileWindows.iconView ? qsTr("Show as List") : qsTr("Show as Icons")
                        onTriggered: root.changeView(!fileWindows.iconView)
                    }
                    CompactMenuItem {
                        objectName: "filesSmallerIcons"
                        included: root.compactWidth && listing.iconView
                        enabled: root.canChangeView && fileWindows.iconSize > 0
                        text: qsTr("Smaller Icons")
                        onTriggered: root.changeIconSize(fileWindows.iconSize - 1)
                    }
                    CompactMenuItem {
                        objectName: "filesLargerIcons"
                        included: root.compactWidth && listing.iconView
                        enabled: root.canChangeView && fileWindows.iconSize < 2
                        text: qsTr("Larger Icons")
                        onTriggered: root.changeIconSize(fileWindows.iconSize + 1)
                    }
                    CompactMenuItem {
                        objectName: "newTab"
                        included: chrome.packed
                        enabled: browser.canAddTab
                        hint: "Ctrl+T"; text: qsTr("New Tab")
                        onTriggered: browser.newTab()
                    }
                    CompactActionItem { objectName: "newWindowTask"; included: root.compactWidth || chrome.packed; command: newWindowAction }
                    ContentMenuAction {
                        id: actionsTerminal
                        objectName: "openFolderInTerminal"
                        owner: actionsMenu
                        inputValid: browser.canOpenTerminal && !browser.busy
                                    && actionsMenu.directoryGeneration === browser.generation
                        terminalFolder: true
                        text: qsTr("Open Current Folder in Terminal")
                        included: true
                        enabled: browser.canOpenTerminal
                    }
                }
            }
            Item {
                Layout.fillWidth: true
                implicitWidth: taskToolbar.inlineActions ? 10 : 0
            }
            // Keep Actions under the pointer while a task enables or disables Undo.
            Item {
                id: undoPlaceholder
                visible: !root.compactWidth && !undoTask.visible
                implicitWidth: undoTask.implicitWidth
                implicitHeight: undoTask.implicitHeight
            }
            ToolbarSymbol { glyph: "undo"; id: undoTask; visible: !root.compactWidth && undoAction.enabled; action: undoAction }
            ToolbarSymbol {
                id: queueButton
                glyph: "queue"
                action: queueAction
                Label {
                    visible: fileTasks.queuedCount > 0
                    anchors.right: parent.right
                    anchors.top: parent.top
                    text: fileTasks.queuedCount
                    font.pixelSize: theme.tokens.font.caption
                    horizontalAlignment: Text.AlignHCenter
                    width: Math.max(height, implicitWidth + 4)
                    color: theme.tokens.colors.text
                    background: Rectangle { radius: height / 2; color: theme.tokens.colors.surface }
                }
            }
            ToolbarSymbol { glyph: "history"; id: taskHistory; visible: !root.compactWidth; action: historyAction }
            Item {
                id: trailingFilter
                visible: chrome.single
                Layout.leftMargin: chrome.separateFilter ? 10 : 2
                implicitWidth: chrome.taskWidth
                implicitHeight: nameFilterButton.implicitHeight
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 0
            Item {
                id: sidebarSlot
                // Keep a visible parent ready for the sidebar while the layout widens.
                Layout.preferredWidth: root.compactWidth || chrome.collapsed ? 0 : (root.width < 700 ? 140 : chrome.leadingWidth)
                Layout.fillHeight: true
            }
            Rectangle {
                id: sidebar
                readonly property color headingInk: chrome.lightSidebarGlass && chrome.splitMaterial
                    ? chrome.focusColor(theme.tokens.colors.muted, Qt.darker(theme.tokens.colors.muted, 1.3)) : theme.tokens.colors.muted
                visible: !chrome.collapsed
                // Dock the sidebar once keyboard focus has left the drawer.
                parent: root.compactWidth || (placesDrawer.visible && placesDrawer.activeFocus)
                    ? placesDrawer.contentItem : sidebarSlot
                anchors.fill: parent
                // Below a separate toolbar the sidebar needs its own rounded frame.
                readonly property int inset: parent === sidebarSlot && !chrome.unified ? chrome.sidebarFrameWidth : 0
                anchors.margins: inset
                // Continue the material below the window controls, alongside navigation.
                anchors.topMargin: chrome.unified && navigationBand.visible && parent === sidebarSlot ? -navigationBand.height : inset
                // Keep the sidebar continuous beside the task footer, including its frame.
                anchors.bottomMargin: statusFooter.besideSidebar && parent === sidebarSlot && statusFooter.visible
                    ? inset - statusFooter.height - statusFooter.Layout.bottomMargin : inset
                Accessible.name: qsTr("Favorite folders and locations")
                color: chrome.splitMaterial ? chrome.sidebarFill : theme.tokens.colors.sidebar
                radius: inset ? chrome.radius - inset : 0
                bottomLeftRadius: parent === sidebarSlot && !inset ? chrome.radius : radius

                property bool favoritesCollapsed: false
                function discloseFavorites(collapse, keyboard) {
                    if (!favoriteList.count || favoriteList.dragKey || favoriteOrderMenu.visible) return
                    const focusHeader = keyboard || favoriteList.activeFocus
                    favoritesCollapsed = collapse
                    if (focusHeader)
                        disclosure.forceActiveFocus(keyboard ? Qt.TabFocusReason : Qt.MouseFocusReason)
                }
                function focusFirst() {
                    if (favoritesCollapsed) {
                        disclosure.forceActiveFocus(Qt.TabFocusReason)
                        return true
                    }
                    if (favoriteToggle.enabled) {
                        favoriteToggle.forceActiveFocus(Qt.TabFocusReason)
                        return true
                    }
                    return favoriteList.focusRow(0, false, Qt.TabFocusReason) || places.focusLocation(0, 1)
                }

                function focusLast() {
                    if (places.focusLocation(places.count - 1, -1, Qt.BacktabFocusReason)
                            || favoriteList.focusRow(favoriteList.count - 1, true, Qt.BacktabFocusReason))
                        return true
                    if (!favoriteToggle.enabled) return false
                    favoriteToggle.forceActiveFocus(Qt.BacktabFocusReason)
                    return true
                }

                ColumnLayout {
                    anchors.fill: parent
                    // Leave eight pixels inside the floating sidebar's four-pixel rim.
                    // Drawers and edge-to-edge sidebars have no inset to compensate.
                    readonly property int sideInset: anchors.margins + chrome.sidebarInset
                    anchors.leftMargin: sideInset
                    anchors.rightMargin: sideInset
                    anchors.margins: 8
                    spacing: 4
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: sidebar.width < 150 ? 0 : 5
                        Label {
                            Layout.fillWidth: true
                            font.pixelSize: theme.tokens.font.caption
                            font.weight: Font.DemiBold
                            text: favoriteList.count ? qsTr("Favorites") : qsTr("Locations")
                            color: sidebar.headingInk
                            padding: 8
                            rightPadding: sidebar.width < 150 ? 0 : 8
                            elide: Text.ElideRight
                        }
                        FavoriteButton {
                            id: disclosure
                            visible: favoriteList.count > 0
                            Layout.preferredWidth: 22
                            focusPolicy: sidebar.favoritesCollapsed ? Qt.TabFocus : Qt.NoFocus
                            Accessible.name: sidebar.favoritesCollapsed ? qsTr("Show Favorites") : qsTr("Hide Favorites")
                            contentItem: Item {
                                PlaceSymbol {
                                    anchors.centerIn: parent
                                    location: "Disclosure"
                                    ink: theme.tokens.colors.muted
                                    rotation: sidebar.favoritesCollapsed ? 0 : 90
                                    Behavior on rotation {
                                        enabled: !theme.reduceMotion
                                        NumberAnimation { duration: 120; easing.type: Easing.OutCubic }
                                    }
                                }
                            }
                            onClicked: sidebar.discloseFavorites(!sidebar.favoritesCollapsed, visualFocus)
                            Keys.onReturnPressed: clicked()
                            Keys.onRightPressed: event => {
                                event.accepted = !event.modifiers
                                if (!event.accepted) return
                                sidebar.discloseFavorites(false, true)
                                favoriteList.focusRow(favoriteList.currentIndex < 0 ? 0 : favoriteList.currentIndex)
                            }
                            Keys.onTabPressed: {
                                if (favoriteToggle.enabled) favoriteToggle.forceActiveFocus(Qt.TabFocusReason)
                                else if (!favoriteList.focusRow(0)) places.focusLocation(0, 1)
                            }
                            Keys.onBacktabPressed: event => event.accepted = placesDrawer.opened && sidebar.focusLast()
                        }
                        FavoriteButton {
                            id: favoriteToggle
                            property bool folderChangedDuringPress: false
                            objectName: "current-folder-favorite"
                            contentItem: Item {
                                implicitWidth: 17
                                implicitHeight: 17
                                PlaceSymbol {
                                    anchors.centerIn: parent
                                    location: browser.currentFavorite ? "StarFilled" : "Star"
                                    ink: browser.currentFavorite || favoriteToggle.hovered ? root.sidebarIcon : theme.tokens.colors.muted
                                }
                            }
                            enabled: browser.canToggleFavorite
                            Accessible.name: browser.currentFavorite ? qsTr("Remove current folder from favorites")
                                : qsTr("Add current folder to favorites")
                            Keys.onTabPressed: event => {
                                if (favoriteList.visible)
                                    event.accepted = favoriteList.focusRow(0, false, Qt.TabFocusReason)
                                else
                                    event.accepted = places.focusLocation(0, 1) || (placesDrawer.opened && sidebar.focusFirst())
                            }
                            Keys.onBacktabPressed: event => {
                                if (sidebar.favoritesCollapsed) disclosure.forceActiveFocus(Qt.BacktabFocusReason)
                                else event.accepted = placesDrawer.opened && sidebar.focusLast()
                            }
                            Keys.onLeftPressed: event => {
                                event.accepted = !event.modifiers && favoriteList.visible
                                if (event.accepted) sidebar.discloseFavorites(true, true)
                            }
                            Connections {
                                target: browser
                                function onPathChanged() {
                                    if (favoriteToggle.pressed)
                                        favoriteToggle.folderChangedDuringPress = true
                                }
                            }
                            onPressed: folderChangedDuringPress = false
                            onCanceled: folderChangedDuringPress = false
                            onClicked: {
                                if (!folderChangedDuringPress)
                                    browser.setCurrentFavorite(!browser.currentFavorite)
                                folderChangedDuringPress = false
                            }
                        }
                    }
                    ListView {
                        id: favoriteList
                        objectName: "favorite-folders"
                        Layout.fillWidth: true
                        Layout.preferredHeight: Math.min(contentHeight, Math.max(44, sidebar.height / 3))
                        visible: count > 0 && !sidebar.favoritesCollapsed
                        onCountChanged: if (!count) sidebar.favoritesCollapsed = false
                        clip: true
                        model: browser.favoriteModel
                        keyNavigationEnabled: false
                        Accessible.name: qsTr("Favorite folders")
                        // A pinned location owns the selection only while its
                        // row is in view. Scrolling or collapsing restores it below.
                        readonly property bool showsCurrent: {
                            if (!visible || !browser.currentFavorite) return false
                            for (const row of contentItem.children) {
                                if (row.openButton?.highlighted && row.y < contentY + height
                                        && row.y + row.height > contentY) return true
                            }
                            return false
                        }
                        readonly property int handleWidth: 24
                        readonly property bool canReorder: count > 1 && root.canChangeView && !listing.Drag.active
                            && !favoriteOrderMenu.visible
                        property string dragKey: ""
                        property var dragOrder: []
                        property point dragOrigin: Qt.point(0, 0)
                        property point dragPoint: dragOrigin
                        property bool dragging: false
                        readonly property int insertionIndex: dragging && containsDrop(dragPoint)
                            ? insertionAt(contentY + dragPoint.y) : -1

                        function containsDrop(point) {
                            return point.x >= 0 && point.x < width && point.y >= 0 && point.y < height
                        }
                        function indexAtHeight(y) {
                            return indexAt(contentX + handleWidth / 2, y)
                        }
                        function insertionAt(y) {
                            const index = indexAtHeight(y)
                            if (index < 0) return y < originY ? 0 : count
                            const row = itemAtIndex(index)
                            return row && y < row.y + row.height / 2 ? index : index + 1
                        }
                        function markerY() {
                            const row = itemAtIndex(insertionIndex)
                            const last = itemAtIndex(insertionIndex - 1)
                            const position = row ? row.y : last ? last.y + last.height : originY + contentHeight
                            return Math.max(0, Math.min(position - contentY, height - 2))
                        }
                        function armReorder(point) {
                            cancelFlick()
                            const order = browser.favoriteOrder
                            const key = order[indexAtHeight(contentY + point.y)]
                            if (!canReorder || !key) return false
                            dragKey = key
                            dragOrder = order
                            dragOrigin = dragPoint = point
                            return true
                        }
                        function trackReorder(point) {
                            if (!dragKey) return
                            dragPoint = point
                            if (Math.max(Math.abs(point.x - dragOrigin.x), Math.abs(point.y - dragOrigin.y))
                                    >= Qt.styleHints.startDragDistance)
                                dragging = true
                        }
                        function finishReorder(point) {
                            const key = dragKey
                            const order = dragOrder
                            const keepFocus = activeFocus
                            const index = dragging && containsDrop(point) ? insertionAt(contentY + point.y) : -1
                            cancelReorder()
                            if (index >= 0 && browser.moveFavoriteBefore(key, order[index] || "", order) && keepFocus)
                                Qt.callLater(favoriteList.focusKey, key, false)
                        }
                        function cancelReorder() {
                            dragKey = ""
                            dragOrder = []
                            dragging = false
                        }
                        onCanReorderChanged: if (!canReorder) cancelReorder()
                        onHeightChanged: cancelReorder()
                        onWidthChanged: cancelReorder()
                        Connections {
                            target: browser
                            function onFavoritesChanged() { favoriteList.cancelReorder() }
                            function onPathChanged() { favoriteList.cancelReorder() }
                        }
                        Shortcut {
                            sequence: "Escape"
                            enabled: favoriteList.dragKey.length > 0
                            autoRepeat: false
                            onActivated: favoriteList.cancelReorder()
                        }
                        MouseArea {
                            id: reorderArea
                            hoverEnabled: true
                            parent: favoriteList
                            anchors.top: parent.top
                            anchors.bottom: parent.bottom
                            anchors.left: parent.left
                            width: favoriteList.handleWidth
                            z: 2
                            visible: favoriteList.count > 1
                            enabled: favoriteList.canReorder
                            acceptedButtons: Qt.LeftButton
                            preventStealing: true
                            cursorShape: pressed ? Qt.ClosedHandCursor : Qt.OpenHandCursor
                            onPressed: mouse => mouse.accepted = favoriteList.armReorder(Qt.point(mouse.x, mouse.y))
                            onPositionChanged: mouse => favoriteList.trackReorder(Qt.point(mouse.x, mouse.y))
                            onReleased: mouse => favoriteList.finishReorder(Qt.point(mouse.x, mouse.y))
                            onCanceled: favoriteList.cancelReorder()
                        }
                        Rectangle {
                            id: favoriteInsertionMarker
                            parent: favoriteList
                            z: 3
                            width: favoriteList.width
                            height: 2
                            y: favoriteList.markerY()
                            visible: favoriteList.insertionIndex >= 0
                            color: theme.tokens.colors.focus
                        }
                        Timer {
                            interval: 25
                            repeat: true
                            readonly property real edge: Math.min(20, favoriteList.height / 4)
                            readonly property real endY: favoriteList.originY + Math.max(0, favoriteList.contentHeight - favoriteList.height)
                            readonly property int direction: favoriteList.dragPoint.y < edge && favoriteList.contentY > favoriteList.originY ? -1
                                : favoriteList.dragPoint.y > favoriteList.height - edge && favoriteList.contentY < endY ? 1 : 0
                            running: favoriteList.insertionIndex >= 0 && direction !== 0
                            onTriggered: favoriteList.contentY = Math.max(favoriteList.originY,
                                Math.min(endY, favoriteList.contentY + 8 * direction))
                        }
                        function focusRow(index, remove = false, reason = Qt.OtherFocusReason) {
                            if (!visible || index < 0 || index >= count)
                                return false
                            currentIndex = index
                            positionViewAtIndex(index, ListView.Contain)
                            forceLayout()
                            if (!currentItem) return false
                            const button = remove ? currentItem.removeButton : currentItem.openButton
                            button.forceActiveFocus(reason)
                            return true
                        }
                        function focusKey(key, remove) {
                            const index = browser.favoriteOrder.indexOf(key)
                            if (!focusRow(index, remove) && !sidebar.focusFirst()) root.focusFiles()
                        }
                        function moveOrFocus(event, step) {
                            if (event.modifiers !== (Qt.ControlModifier | Qt.ShiftModifier)) {
                                focusRow(currentIndex + step)
                                return
                            }
                            const row = currentItem
                            if (!row || event.isAutoRepeat || root.chromeBlocked || listing.Drag.active) return
                            const order = browser.favoriteOrder
                            const key = row.favoriteEntry.key
                            const neighbor = order[order.indexOf(key) + step]
                            const remove = row.removeButton.activeFocus
                            if (neighbor && browser.moveFavorite(key, neighbor, step))
                                Qt.callLater(favoriteList.focusKey, key, remove)
                        }
                        Keys.onLeftPressed: event => {
                            event.accepted = !event.modifiers
                            if (event.accepted) sidebar.discloseFavorites(true, true)
                        }
                        Keys.onUpPressed: event => moveOrFocus(event, -1)
                        Keys.onDownPressed: event => moveOrFocus(event, 1)
                        Keys.onPressed: event => {
                            if (event.key === Qt.Key_Menu || (event.key === Qt.Key_F10 && event.modifiers === Qt.ShiftModifier)) {
                                if (currentItem && !event.isAutoRepeat) favoriteOrderMenu.openFor(currentItem)
                                event.accepted = true
                                return
                            }
                            if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                focusRow(event.key === Qt.Key_Home ? 0 : count - 1)
                                event.accepted = true
                            }
                        }
                        // Keep the focused button when ListView refocuses a moved row.
                        delegate: FocusScope {
                            id: favoriteRow
                            objectName: "favorite-row-" + index
                            required property int index
                            required property var favoriteEntry
                            readonly property var place: places.model.find(entry =>
                                entry.standard && entry.path === favoriteEntry.path)
                            readonly property string symbol: place?.label ?? "Folder"
                            readonly property alias openButton: openFavorite
                            readonly property alias removeButton: removeFavorite
                            readonly property alias dragHandle: favoriteGrip
                            readonly property string dropMode: openFavorite.dropMode
                            width: ListView.view.width
                            height: favoriteButtons.implicitHeight
                            Rectangle {
                                anchors.fill: parent
                                radius: theme.highContrast ? theme.tokens.radius.medium : height / 2
                                color: openFavorite.highlighted ? root.sidebarSelection
                                    : openFavorite.hovered ? theme.tokens.colors.panel : "transparent"
                            }
                            RowLayout {
                                id: favoriteButtons
                                anchors.fill: parent
                                spacing: 0

                                Item {
                                    id: favoriteGrip
                                    visible: favoriteList.count > 1
                                    Layout.preferredWidth: favoriteList.handleWidth
                                    Layout.fillHeight: true
                                    PlaceSymbol {
                                        anchors.verticalCenter: parent.verticalCenter
                                        anchors.left: parent.left
                                        anchors.leftMargin: 6
                                        readonly property bool dragging: favoriteList.dragKey === favoriteRow.favoriteEntry.key
                                        readonly property bool targeted: reorderArea.containsMouse
                                            && favoriteList.indexAt(favoriteList.contentX + reorderArea.mouseX,
                                                favoriteList.contentY + reorderArea.mouseY) === favoriteRow.index
                                        location: dragging || targeted ? "Grip" : favoriteRow.symbol
                                        ink: location === "Grip" ? theme.tokens.colors.muted : root.sidebarIcon
                                    }
                                    Accessible.ignored: true
                                }
                                ItemDelegate {
                                    id: openFavorite
                                    readonly property string dropMode: favoriteDrop.showingTarget ? favoriteDrop.mode : ""
                                    objectName: "open-favorite-" + favoriteRow.index
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    text: favoriteRow.place ? qsTr(favoriteRow.place.label) : favoriteRow.favoriteEntry.label
                                    Accessible.name: qsTr("Open favorite %1").arg(text)
                                    Accessible.description: favoriteRow.favoriteEntry.path
                                    SidebarPathHint { row: openFavorite; list: favoriteList; receivingDrag: favoriteDrop.containsDrag }
                                    highlighted: browser.path === favoriteRow.favoriteEntry.path
                                    contentItem: Label {
                                        leftPadding: favoriteList.count === 1 && width >= 76 ? favoriteList.handleWidth : 0
                                        PlaceSymbol {
                                            visible: parent.leftPadding > 0
                                            anchors.verticalCenter: parent.verticalCenter
                                            location: favoriteRow.symbol
                                            ink: root.sidebarIcon
                                        }
                                        text: openFavorite.text
                                        textFormat: Text.PlainText
                                        color: openFavorite.highlighted ? root.currentLocationText : theme.tokens.colors.text
                                        elide: Text.ElideRight
                                        rightPadding: moveBadge.visible ? moveBadge.implicitWidth + 4 : 0
                                    }
                                    background: Rectangle {
                                        radius: theme.highContrast ? theme.tokens.radius.medium : height / 2
                                        color: "transparent"
                                        border.width: openFavorite.visualFocus || openFavorite.dropMode.length > 0 ? 2 : 0
                                        border.color: theme.tokens.colors.focus
                                    }
                                    onActiveFocusChanged: if (activeFocus) {
                                        favoriteList.currentIndex = favoriteRow.index
                                        favoriteList.positionViewAtIndex(favoriteRow.index, ListView.Contain)
                                    }
                                    Keys.onReturnPressed: clicked()
                                    Keys.onTabPressed: removeFavorite.forceActiveFocus(Qt.TabFocusReason)
                                    Keys.onBacktabPressed: event => {
                                        if (favoriteRow.index > 0) {
                                            event.accepted = favoriteList.focusRow(favoriteRow.index - 1, true, Qt.BacktabFocusReason)
                                        } else if (favoriteToggle.enabled) {
                                            favoriteToggle.forceActiveFocus(Qt.BacktabFocusReason)
                                        } else {
                                            event.accepted = placesDrawer.opened && sidebar.focusLast()
                                        }
                                    }
                                    onClicked: {
                                        browser.openFavorite(favoriteRow.favoriteEntry.key)
                                        root.returnFromPlaces()
                                    }
                                    TapHandler {
                                        acceptedButtons: Qt.RightButton
                                        onTapped: favoriteOrderMenu.openFor(favoriteRow)
                                    }
                                    Label {
                                        id: moveBadge
                                        anchors.right: parent.right
                                        anchors.verticalCenter: parent.verticalCenter
                                        anchors.rightMargin: 4
                                        visible: openFavorite.dropMode === "move"
                                        text: "Move"
                                        font.pixelSize: theme.tokens.font.caption
                                        color: theme.tokens.colors.text
                                        background: Rectangle { color: theme.tokens.colors.surface }
                                    }
                                    FileDropArea {
                                        id: favoriteDrop
                                        anchors.fill: parent
                                        destinationKind: "favorite"
                                        destinationIndex: favoriteRow.index
                                    }
                                }
                                FavoriteButton {
                                    id: removeFavorite
                                    contentItem: Item {
                                        implicitWidth: 17
                                        implicitHeight: 17
                                        PlaceSymbol {
                                            anchors.centerIn: parent
                                            location: "Remove"
                                            ink: removeFavorite.hovered ? theme.tokens.colors.error : theme.tokens.colors.muted
                                        }
                                    }
                                    Accessible.name: qsTr("Remove favorite %1").arg(openFavorite.text)
                                    Accessible.description: favoriteRow.favoriteEntry.path
                                    onActiveFocusChanged: if (activeFocus) {
                                        favoriteList.currentIndex = favoriteRow.index
                                        favoriteList.positionViewAtIndex(favoriteRow.index, ListView.Contain)
                                    }
                                    Keys.onReturnPressed: clicked()
                                    Keys.onBacktabPressed: openFavorite.forceActiveFocus(Qt.BacktabFocusReason)
                                    Keys.onTabPressed: event => {
                                        const next = favoriteRow.index + 1
                                        event.accepted = next < favoriteList.count
                                            ? favoriteList.focusRow(next, false, Qt.TabFocusReason)
                                            : places.focusLocation(0, 1) || (placesDrawer.opened && sidebar.focusFirst())
                                    }
                                    onClicked: {
                                        Qt.callLater(root.focusAfterFavoriteRemoval)
                                        browser.removeFavorite(favoriteRow.favoriteEntry.key)
                                    }
                                }
                            }
                        }
                    }
                    Label {
                        visible: favoriteList.count > 0 && !root.compactHeight
                        font.pixelSize: theme.tokens.font.caption
                        font.weight: Font.DemiBold
                        text: qsTr("Locations")
                        color: sidebar.headingInk
                        padding: 8
                    }
                    Rectangle {
                        visible: favoriteList.count > 0 && root.compactHeight
                        Layout.fillWidth: true
                        Layout.preferredHeight: 1
                        color: theme.tokens.colors.border
                    }
                    ListView {
                        id: places
                        Luma.PixelScroll {
                            id: placesScroll
                            view: places
                            enabled: places.visible && places.interactive && bottom > places.originY
                            reduceMotion: theme.reduceMotion
                        }
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        clip: true
                        model: browser.places
                        keyNavigationEnabled: false
                        Accessible.name: qsTr("Locations")
                        FileDropArea {
                            id: placesDrop
                            parent: places
                            anchors.fill: parent
                            destinationKind: "place"
                            rowAt: function(event) {
                                const point = places.mapToItem(places.contentItem, event.x, event.y)
                                const index = places.indexAt(point.x, point.y)
                                const row = places.itemAtIndex(index)
                                return row && point.y >= row.y + row.button.y ? index : -1
                            }
                            rowBounds: function(index) {
                                const item = places.itemAtIndex(index)?.button
                                return item ? item.mapToItem(placesDrop, 0, 0, item.width, item.height) : null
                            }
                        }
                        function focusLocation(start, step, reason = Qt.TabFocusReason) {
                            const locations = model
                            for (let index = start; index >= 0 && index < locations.length; index += step) {
                                if (!locations[index].available) continue
                                currentIndex = index
                                positionViewAtIndex(index, ListView.Contain)
                                forceLayout()
                                if (!currentItem) return false
                                currentItem.button.forceActiveFocus(reason)
                                return true
                            }
                            return false
                        }
                        Keys.onUpPressed: focusLocation(currentIndex - 1, -1)
                        Keys.onDownPressed: focusLocation(currentIndex + 1, 1)
                        Keys.onPressed: event => {
                            if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                const first = event.key === Qt.Key_Home
                                focusLocation(first ? 0 : count - 1, first ? 1 : -1)
                                event.accepted = true
                            }
                        }
                        delegate: Item {
                            id: locationRow
                            required property int index
                            required property var modelData
                            readonly property alias button: locationButton
                            width: ListView.view.width
                            height: locationButton.y + locationButton.height
                            Label {
                                id: volumeHeading
                                visible: !root.compactHeight && locationRow.modelData.mount
                                    && locationRow.index > 0 && !places.model[locationRow.index - 1]?.mount
                                width: parent.width
                                height: visible ? 36 : 0
                                leftPadding: 8
                                bottomPadding: 6
                                verticalAlignment: Text.AlignBottom
                                font.pixelSize: theme.tokens.font.caption
                                font.weight: Font.DemiBold
                                color: sidebar.headingInk
                                text: qsTr("Volumes")
                            }
                            LocationButton {
                                id: locationButton
                                index: locationRow.index
                                modelData: locationRow.modelData
                                y: volumeHeading.height
                                width: parent.width
                            }
                        }
                        component LocationButton: ItemDelegate {
                            id: placeRow
                            objectName: "place-row-" + index
                            required property int index
                            required property var modelData
                            readonly property string dropMode: placesDrop.showingTarget && placesDrop.row === index
                                ? placesDrop.mode : ""
                            readonly property bool readOnlyLocation: modelData.available && modelData.read_only
                            text: modelData.standard ? qsTr(modelData.label) : modelData.label
                            enabled: modelData.available
                            highlighted: browser.path === modelData.path && !favoriteList.showsCurrent
                            Accessible.description: modelData.path
                            SidebarPathHint { row: placeRow; list: places; receivingDrag: placesDrop.containsDrag }
                            Accessible.name: text + (!modelData.available ? qsTr(", unavailable location")
                                : readOnlyLocation ? qsTr(", read-only location") : "")
                            onActiveFocusChanged: if (activeFocus) {
                                places.currentIndex = index
                                places.positionViewAtIndex(index, ListView.Contain)
                            }
                            Keys.onTabPressed: event => {
                                event.accepted = placesDrawer.opened && (places.focusLocation(index + 1, 1) || sidebar.focusFirst())
                            }
                            Keys.onBacktabPressed: event => {
                                event.accepted = false
                                if (placesDrawer.opened) {
                                    if (places.focusLocation(index - 1, -1, Qt.BacktabFocusReason)) {
                                        event.accepted = true
                                        return
                                    }
                                } else if (index !== places.model.findIndex(location => location.available)) {
                                    return
                                }
                                if (favoriteList.visible) {
                                    event.accepted = favoriteList.focusRow(favoriteList.count - 1, true, Qt.BacktabFocusReason)
                                } else if (favoriteToggle.enabled) {
                                    favoriteToggle.forceActiveFocus(Qt.BacktabFocusReason)
                                    event.accepted = true
                                } else if (sidebar.favoritesCollapsed) {
                                    disclosure.forceActiveFocus(Qt.BacktabFocusReason)
                                    event.accepted = true
                                } else if (placesDrawer.opened) {
                                    event.accepted = sidebar.focusLast()
                                }
                            }
                            Keys.onReturnPressed: clicked()
                            onClicked: { browser.place(index); root.returnFromPlaces(); }
                            contentItem: Label {
                                leftPadding: width < 88 ? 0 : (width < 120 ? 20 : 24)
                                PlaceSymbol {
                                    visible: parent.leftPadding > 0
                                    anchors.verticalCenter: parent.verticalCenter
                                    location: placeRow.modelData.mount ? "Filesystem"
                                        : placeRow.modelData.standard ? placeRow.modelData.label : "Folder"
                                    ink: !placeRow.enabled ? theme.tokens.colors.disabled
                                        : root.sidebarIcon
                                }
                                rightPadding: placeRow.readOnlyLocation ? (width < 120 ? 15 : 18) : 0
                                Item {
                                    visible: placeRow.readOnlyLocation && !placeRow.dropMode.length
                                    anchors.right: parent.right
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: 14
                                    height: 14
                                    Accessible.ignored: true
                                    Rectangle {
                                        x: 4; y: 1; width: 6; height: 9; radius: 3
                                        color: "transparent"
                                        border.color: theme.tokens.colors.muted
                                    }
                                    Rectangle {
                                        x: 2; y: 6; width: 10; height: 7; radius: 2
                                        color: theme.tokens.colors.muted
                                    }
                                }
                                text: placeRow.text
                                textFormat: Text.PlainText
                                color: !placeRow.enabled ? theme.tokens.colors.disabled
                                    : placeRow.highlighted ? root.currentLocationText : theme.tokens.colors.text
                                elide: Text.ElideRight
                            }
                            background: Rectangle {
                                radius: theme.highContrast ? theme.tokens.radius.medium : height / 2
                                color: placeRow.highlighted ? root.sidebarSelection
                                    : placeRow.hovered && !placesScroll.active && !places.moving
                                        ? theme.tokens.colors.panel : theme.tokens.colors.transparent
                                border.width: placeRow.visualFocus || placeRow.dropMode.length > 0 ? 2 : 0
                                border.color: theme.tokens.colors.focus
                            }
                            Label {
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.rightMargin: 4
                                visible: placeRow.dropMode === "move"
                                text: "Move"
                                font.pixelSize: theme.tokens.font.caption
                                color: theme.tokens.colors.text
                                background: Rectangle { color: theme.tokens.colors.surface }
                            }
                        }
                    }
                }
            }
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: 0
                Item {
                    id: separateViewToolsSlot
                    Layout.fillWidth: true
                    visible: !root.shortBrowser && !viewTools.inlineTools
                    Layout.leftMargin: 8
                    Layout.rightMargin: 8
                    implicitHeight: viewTools.implicitHeight
                }
                RowLayout {
                    id: viewTools
                    spacing: chrome.packed ? 0 : 5
                    readonly property bool inlineTools: !root.shortBrowser && root.width >= implicitWidth + (chrome.navigationOnly ? 250 : 460)
                    parent: inlineTools ? viewToolsSlot : separateViewToolsSlot
                    anchors.fill: parent
                    ToolbarPicker { id: sort; model: [qsTr("Name"), qsTr("Size"), qsTr("Modified"), qsTr("Kind")]; currentIndex: browser.sortIndex; Accessible.name: qsTr("Sort files"); onActivated: browser.setSort(currentIndex) }
                    ToolbarSymbol {
                        id: descending
                        glyph: checked ? "descending" : "ascending"
                        checkable: true
                        checked: browser.descending
                        Accessible.name: qsTr("Descending order")
                        hintText: checked ? qsTr("Sort ascending") : qsTr("Sort descending")
                        onClicked: browser.setDescending(checked)
                    }
                    Item { Layout.fillWidth: true }
                    ToolbarSymbol {
                        id: hidden
                        visible: !chrome.packed
                        glyph: checked ? "visible" : "hidden"
                        checkable: true
                        checked: browser.showHidden
                        text: qsTr("Hidden files")
                        hintText: checked ? qsTr("Hide hidden files (Ctrl+H)") : qsTr("Show hidden files (Ctrl+H)")
                        onToggled: browser.setHidden(checked)
                    }
                    ToolbarPicker {
                        id: iconSizeControl
                        labelWidth: 136
                        sizePicker: true
                        visible: listing.iconView && !root.compactWidth
                        enabled: root.canChangeView
                        Accessible.name: qsTr("Icon size")
                        model: [qsTr("Small Icons"), qsTr("Medium Icons"), qsTr("Large Icons")]
                        currentIndex: fileWindows.iconSize
                        onActivated: index => root.changeIconSize(index)
                        onVisibleChanged: if (!visible && popup) popup.close()
                    }
                    ToolbarSymbol {
                        glyph: fileWindows.iconView ? "list" : "grid"
                        id: changeViewButton
                        visible: !root.compactWidth
                        enabled: root.canChangeView
                        text: fileWindows.iconView ? qsTr("List") : qsTr("Icons")
                        Accessible.name: fileWindows.iconView ? qsTr("Show as List") : qsTr("Show as Icons")
                        onClicked: root.changeView(!fileWindows.iconView)
                    }
                }
                ListingWarning {
                    text: [browser.tabSessionError, browser.favoriteWarning, browser.addressError,
                           browser.error].filter(message => message.length > 0).join("\n")
                }
                Item {
                    id: nameFilterSlot
                    visible: root.nameFilterOpen && !root.shortBrowser
                    Layout.fillWidth: true
                    Layout.preferredHeight: nameFilterInput.implicitHeight
                    Layout.margins: 6
                    TextField {
                        id: nameFilterInput
                        parent: root.shortBrowser ? addressToolbar : nameFilterSlot
                        anchors.right: parent === nameFilterSlot ? parent.right : undefined
                        width: Math.min(304, parent.width)
                        implicitHeight: root.shortBrowser ? 24 : 30
                        leftPadding: width >= 140 ? 30 : 6
                        rightPadding: clearQuery.visible ? 30 : 8
                        color: theme.tokens.colors.text
                        placeholderTextColor: theme.tokens.colors.muted
                        background: Rectangle {
                            radius: height / 2
                            color: theme.tokens.colors.panel
                            border.width: nameFilterInput.activeFocus ? 2 : 1
                            border.color: nameFilterInput.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                            Rectangle {
                                visible: nameFilterInput.width >= 140
                                x: 10
                                y: Math.round(parent.height / 2) - 7
                                width: 11; height: 11; radius: 6
                                color: "transparent"
                                border.width: 1.5
                                border.color: theme.tokens.colors.muted
                                Rectangle {
                                    x: 9; y: 8
                                    width: 6; height: 2; radius: 1
                                    rotation: 45
                                    transformOrigin: Item.Left
                                    color: theme.tokens.colors.muted
                                }
                            }
                        }
                        ToolbarSymbol {
                            id: clearQuery
                            anchors.right: parent.right
                            anchors.rightMargin: 3
                            anchors.verticalCenter: parent.verticalCenter
                            width: height
                            height: Math.min(24, parent.height - 4)
                            visible: nameFilterInput.length > 0 && nameFilterInput.width >= 80
                            glyph: "clearText"
                            glyphInk: hovered ? theme.tokens.colors.text : theme.tokens.colors.muted
                            Accessible.name: qsTr("Clear search text")
                            onClicked: {
                                browser.setNameFilter("")
                                nameFilterInput.forceActiveFocus(Qt.OtherFocusReason)
                            }
                        }
                        Layout.fillWidth: true
                        visible: root.nameFilterOpen
                        placeholderText: qsTr("Filter folder names")
                        Accessible.name: placeholderText
                        maximumLength: 256
                        selectByMouse: true
                        text: browser.nameFilter
                        onTextEdited: browser.setNameFilter(text)
                        onAccepted: root.focusFiles()
                        Keys.onEscapePressed: root.closeNameFilter(true)
                    }
                }
                Rectangle {
                    id: sortHeadings
                    Layout.fillWidth: true
                    implicitHeight: 28
                    visible: listing.detailedColumns
                    color: theme.highContrast ? theme.tokens.colors.panel : listing.listBase
                    Rectangle {
                        anchors.bottom: parent.bottom
                        width: parent.width
                        height: 1
                        color: theme.tokens.colors.border
                        opacity: theme.highContrast ? 1 : 0.55
                    }
                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: listing.columnPadding
                        anchors.rightMargin: listing.columnPadding
                        spacing: listing.columnGap
                        SortColumnButton {
                            id: sortNameColumn
                            sortField: 0
                            text: qsTr("Name")
                            leftPadding: listing.listIconWidth + listing.columnGap
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            Layout.fillHeight: true
                        }
                        SortColumnButton {
                            id: sortKindColumn
                            sortField: 3
                            text: qsTr("Kind")
                            Layout.preferredWidth: listing.kindColumnWidth
                            Layout.fillHeight: true
                        }
                        SortColumnButton {
                            id: sortModifiedColumn
                            sortField: 2
                            text: qsTr("Modified")
                            Layout.preferredWidth: listing.modifiedColumnWidth
                            Layout.fillHeight: true
                        }
                        SortColumnButton {
                            id: sortSizeColumn
                            sortField: 1
                            text: qsTr("Size")
                            alignRight: true
                            Layout.preferredWidth: listing.sizeColumnWidth
                            Layout.fillHeight: true
                        }
                    }
                    FontMetrics { id: fitMetrics }
                    Repeater {
                        model: [sortKindColumn, sortModifiedColumn, sortSizeColumn]
                        delegate: MouseArea {
                            id: divider
                            required property int index
                            required property var modelData
                            width: listing.columnGap
                            height: parent.height
                            x: listing.columnPadding + modelData.x - width
                            enabled: root.canChangeView
                            cursorShape: Qt.SplitHCursor
                            hoverEnabled: true
                            preventStealing: true
                            property real startX
                            property var startWidths
                            onPressed: mouse => {
                                startX = mapToItem(sortHeadings, mouse.x, mouse.y).x
                                startWidths = [sortNameColumn.width, sortKindColumn.width,
                                               sortModifiedColumn.width, sortSizeColumn.width]
                            }
                            onDoubleClicked: mouse => {
                                if (!startWidths) return
                                const first = listing.itemAtIndex(listing.indexAt(1, listing.contentY + 1))
                                if (!first) return
                                const widths = startWidths.slice()
                                startWidths = null
                                const minimum = listing.minimumWidths
                                const limit = widths.reduce((sum, w, i) =>
                                    sum + w - (i === index ? 0 : minimum[i]), 0)
                                let target = minimum[index]
                                if (index === 0) {
                                    const inset = listing.listIconWidth + listing.columnGap
                                    target = Math.max(target, inset +
                                        browser.fittedNameWidth(first.nameLabel.font, limit - inset))
                                } else {
                                    fitMetrics.font = first.detailCells[index].font
                                    for (const sample of browser.columnSamples(index)) {
                                        const label = index === 1 ? qsTranslate("FilesKind", sample)
                                            : fileDate.label(sample[0], sample[1])
                                        target = Math.max(target, Math.ceil(fitMetrics.advanceWidth(label)) + 1)
                                        if (target >= limit) break
                                    }
                                }
                                // Grow into the columns on the right first. When
                                // they reach their minimum, use remaining space on the left.
                                let needed = Math.min(target, limit) - widths[index]
                                const donors = index === 0 ? [1, 2, 3] : index === 1 ? [2, 3, 0] : [3, 0, 1]
                                for (const i of donors) {
                                    if (!needed) break
                                    const take = Math.min(needed, widths[i] - minimum[i])
                                    widths[i] -= take
                                    widths[index] += take
                                    needed -= take
                                }
                                fileWindows.setColumnWidths(widths[1], widths[2], widths[3])
                            }
                            onPositionChanged: mouse => {
                                if (!pressed || !startWidths) return
                                const dx = Math.round(mapToItem(sortHeadings, mouse.x, mouse.y).x - startX)
                                const widths = startWidths.slice()
                                const minimum = listing.minimumWidths
                                const shift = Math.max(minimum[index] - widths[index],
                                    Math.min(dx, widths[index + 1] - minimum[index + 1]))
                                widths[index] += shift
                                widths[index + 1] -= shift
                                listing.dragWidths = shift ? widths.slice(1) : null
                            }
                            onReleased: {
                                const widths = listing.dragWidths
                                if (widths) fileWindows.setColumnWidths(widths[0], widths[1], widths[2])
                                listing.dragWidths = null
                                startWidths = null
                            }
                            onCanceled: {
                                listing.dragWidths = null
                                startWidths = null
                            }
                            Rectangle {
                                anchors.verticalCenter: parent.verticalCenter
                                x: Math.round((parent.width - width) / 2)
                                width: divider.pressed || divider.containsMouse ? 2 : 1
                                height: divider.pressed || divider.containsMouse ? 20 : 14
                                radius: 1
                                color: divider.pressed || divider.containsMouse
                                    ? theme.tokens.colors.accent : theme.tokens.colors.border
                            }
                        }
                    }
                }
                GridView {
                    id: listing
                    objectName: "files-list"
                    Luma.PixelScroll {
                        id: listingScroll
                        view: listing
                        enabled: listing.interactive && bottom > listing.originY
                        reduceMotion: theme.reduceMotion
                    }
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    focus: true
                    activeFocusOnTab: true
                    model: browser
                    currentIndex: browser.selectedRow
                    keyNavigationEnabled: false
                    readonly property bool iconView: fileWindows.iconView
                    readonly property bool detailedColumns: !iconView && root.width >= 760 && !root.compactHeight
                    readonly property bool bandedRows: !iconView && !theme.highContrast
                    readonly property bool roundedRows: !iconView && (detailedColumns || !theme.highContrast)
                    readonly property int columnPadding: 8
                    readonly property int columnGap: 10
                    // Keep the list canvas continuous with the dark status bar.
                    // Real rows and the unoccupied area share the same two fills.
                    readonly property color listBase: theme.scheme === "dark"
                        ? theme.tokens.colors.window : theme.tokens.colors.surface
                    readonly property color alternateRow: theme.scheme === "dark"
                        ? Qt.tint(listBase, "#08ffffff") : theme.tokens.colors.window
                    // The exported menu borrows keyboard focus while operating on
                    // this selection. Keep the highlight only for the focused pane.
                    readonly property bool vividSelection: !theme.highContrast
                        && ((root.active && activeFocus) || (chrome.presentedMenu !== null && focus))
                    readonly property int listIconWidth: root.shortBrowser ? 18 : detailedColumns ? 18 : 25
                    Rectangle {
                        parent: listing
                        anchors.fill: parent
                        z: -1
                        visible: listing.bandedRows
                        color: listing.listBase
                        // Continue odd rows below the model without adding selectable items.
                        readonly property int firstOddRow: listing.count % 2 ? listing.count : listing.count + 1
                        readonly property real firstBand: firstOddRow * listing.rowHeight
                            + listing.originY - listing.contentY
                        Repeater {
                            id: emptyBands
                            model: parent.visible && listing.count > 0 ? Math.max(0, Math.ceil((parent.height - parent.firstBand)
                                / (2 * listing.rowHeight))) : 0
                            Rectangle {
                                required property int index
                                x: 3
                                y: parent.firstBand + index * 2 * listing.rowHeight
                                width: Math.max(0, parent.width - 6)
                                height: listing.rowHeight
                                radius: 6
                                color: listing.alternateRow
                            }
                        }
                    }
                    // Keep user widths while the window temporarily narrows.
                    // Name fills the space left by the three metadata columns.
                    readonly property var minimumWidths: fileWindows.columnMinimums
                    property var dragWidths: null
                    readonly property var metadataWidths: dragWidths ?? fileWindows.columnWidths
                    readonly property real columnScale: {
                        const room = width - 2 * columnPadding - 3 * columnGap
                            - minimumWidths.reduce((a, b) => a + b, 0)
                        const extra = metadataWidths.reduce((sum, w, i) => sum + w - minimumWidths[i + 1], 0)
                        return extra > 0 ? Math.max(0, Math.min(1, room / extra)) : 1
                    }
                    function metadataWidth(index) {
                        const minimum = minimumWidths[index + 1]
                        return minimum + Math.floor((metadataWidths[index] - minimum) * columnScale)
                    }
                    readonly property int kindColumnWidth: metadataWidth(0)
                    readonly property int modifiedColumnWidth: metadataWidth(1)
                    readonly property int sizeColumnWidth: metadataWidth(2)
                    readonly property int iconSize: fileWindows.iconSize
                    readonly property var iconMetrics: [
                        { columnWidth: 94, iconWidth: 34, rowHeight: 78, shortIconWidth: 24, shortRowHeight: 56 },
                        { columnWidth: 112, iconWidth: 44, rowHeight: 96, shortIconWidth: 30, shortRowHeight: 68 },
                        { columnWidth: 148, iconWidth: 62, rowHeight: 126, shortIconWidth: 40, shortRowHeight: 92 }
                    ][iconSize]
                    readonly property int iconWidth: root.shortBrowser ? iconMetrics.shortIconWidth : iconMetrics.iconWidth
                    readonly property int tileGutter: iconView ? 8 : 0
                    readonly property int columnCount: iconView
                        ? Math.max(1, Math.floor(width / iconMetrics.columnWidth)) : 1
                    readonly property int rowHeight: iconView
                        ? (root.shortBrowser ? iconMetrics.shortRowHeight : iconMetrics.rowHeight) : (root.shortBrowser ? 30 : detailedColumns ? (theme.highContrast ? 34 : 26) : 48)
                    cellWidth: iconView ? Math.max(1, Math.floor(width / columnCount)) : Math.max(1, width)
                    cellHeight: rowHeight
                    // Split the trailing gutter and the remainder of integer cell widths.
                    leftMargin: iconView ? Math.floor((width - columnCount * cellWidth + tileGutter) / 2) : 0
                    rightMargin: -leftMargin
                    readonly property bool thumbnailsEnabled: iconView && root.visible && root.visibility !== Window.Minimized
                    readonly property int firstVisibleIndex: Math.max(0, Math.floor((contentY - originY) / rowHeight)) * columnCount
                    readonly property int endVisibleIndex: Math.min(count, Math.ceil((contentY - originY + height) / rowHeight) * columnCount)
                    onFirstVisibleIndexChanged: thumbnailDemand.restart()
                    onEndVisibleIndexChanged: thumbnailDemand.restart()
                    onThumbnailsEnabledChanged: {
                        if (thumbnailsEnabled) thumbnailDemand.restart()
                        else {
                            thumbnailDemand.stop()
                            fileThumbnails.viewport(browser, -1, 0)
                        }
                    }
                    Timer {
                        id: thumbnailDemand
                        interval: 65
                        onTriggered: if (listing.thumbnailsEnabled)
                            fileThumbnails.viewport(browser, listing.firstVisibleIndex, listing.endVisibleIndex)
                    }
                    Connections {
                        target: browser
                        function onChanged() {
                            if (listing.thumbnailsEnabled) thumbnailDemand.restart()
                        }
                    }
                    property var iconSizeAnchor: null
                    Connections {
                        target: fileWindows
                        function onIconSizeChanging() {
                            if (!listing.iconView || listing.iconSizeAnchor) return
                            listing.cancelFlick()
                            marquee.cancel()
                            fileDrop.resetDrag()
                            fileMenu.close()
                            const current = listing.currentIndex
                            const keepCurrent = current >= listing.firstVisibleIndex && current < listing.endVisibleIndex
                            listing.iconSizeAnchor = {
                                index: keepCurrent ? current : listing.firstVisibleIndex,
                                mode: keepCurrent ? GridView.Contain : GridView.Beginning,
                                generation: browser.generation
                            }
                            Qt.callLater(listing.restoreIconSizeAnchor)
                        }
                    }
                    function restoreIconSizeAnchor() {
                        const anchor = iconSizeAnchor
                        iconSizeAnchor = null
                        if (!anchor || !iconView || !count || anchor.generation !== browser.generation) return
                        forceLayout()
                        positionViewAtIndex(Math.min(count - 1, anchor.index), anchor.mode)
                    }
                    function revealCurrent() {
                        if (currentIndex < 0) return
                        forceLayout()
                        positionViewAtIndex(currentIndex, GridView.Contain)
                    }
                    onIconViewChanged: {
                        fileDrop.resetDrag()
                        fileMenu.close()
                        Qt.callLater(revealCurrent)
                    }
                    onColumnCountChanged: if (iconView && !moving && !iconSizeAnchor) Qt.callLater(revealCurrent)
                    function navigateRows(distance, modifiers) {
                        const before = browser.selectedRow
                        browser.stepModified(distance, modifiers)
                        // A boundary key still reveals the same row after mouse scrolling.
                        if (before >= 0 && browser.selectedRow === before)
                            positionViewAtIndex(before, GridView.Contain)
                    }
                    function moveVertically(direction, modifiers) {
                        const current = browser.selectedRow
                        const nextRowStart = (Math.floor(current / columnCount) + direction) * columnCount
                        if (iconView && current >= 0 && (nextRowStart < 0 || nextRowStart >= count)) {
                            revealCurrent()
                            return
                        }
                        navigateRows(direction * columnCount, modifiers)
                    }
                    function moveHorizontally(direction, event) {
                        if (!iconView) { event.accepted = false; return }
                        nameJump.clear()
                        const current = browser.selectedRow
                        const delta = effectiveLayoutDirection === Qt.RightToLeft ? -direction : direction
                        const target = current + delta
                        if (current < 0 || (target >= 0 && target < count
                                && Math.floor(current / columnCount) === Math.floor(target / columnCount)))
                            navigateRows(current < 0 ? 1 : delta, event.modifiers)
                        else revealCurrent()
                        event.accepted = true
                    }
                    property real previousViewportHeight: 0
                    onHeightChanged: {
                        const before = previousViewportHeight
                        previousViewportHeight = height
                        if (!currentItem || moving || height >= before) return
                        const offset = contentY
                        const bottom = currentItem.y + currentItem.height
                        if (currentItem.y < offset || bottom > offset + before || bottom <= offset + height) return
                        const index = currentIndex
                        Qt.callLater(function() {
                            if (currentIndex === index && contentY === offset && !moving)
                                positionViewAtIndex(index, GridView.Contain)
                        })
                    }
                    Luma.NameJump {
                        id: nameJump
                        available: root.active && listing.activeFocus && !root.chromeBlocked
                            && !root.previewVisible && !browser.busy
                        modelGeneration: browser.generation
                        pick: (prefix, includeCurrent) => browser.pickNamePrefix(prefix, includeCurrent)
                    }
                    Accessible.role: Accessible.List
                    Accessible.name: qsTr("Files in this folder")
                    readonly property bool _lumaReportsAccessibleSelection: true
                    FileSelectionEvents {
                        id: selectionEvents
                        fileBrowser: listing.model
                        view: listing
                        publishAllowed: root.active
                    }
                    // Qt rejects a DropArea below the drag source in the item tree.
                    Drag.source: fileDragSource
                    Drag.dragType: Drag.Automatic
                    Drag.supportedActions: Qt.CopyAction
                    Drag.onDragFinished: {
                        Drag.active = false
                        fileTasks.endFileDrag()
                    }
                    function startFileDrag(moving) {
                        const payload = fileTasks.beginFileDrag(fileDragSource, moving)
                        if (!payload["text/uri-list"]) return
                        Drag.mimeData = payload
                        Drag.active = true
                    }
                    Item { id: fileDragSource }
                    FileDropArea {
                        id: fileDrop
                        parent: listing
                        anchors.fill: parent
                        readonly property int folderRow: {
                            const item = listing.itemAtIndex(row)
                            return item && item.entryInfo.directory ? row : -1
                        }
                        rowAt: function(event) {
                            const point = listing.mapToItem(listing.contentItem, event.x, event.y)
                            return listing.indexAt(point.x, point.y)
                        }
                        rowBounds: function(index) {
                            const item = listing.itemAtIndex(index)
                            return item ? item.mapToItem(fileDrop, 0, 0, item.width, item.height) : null
                        }
                    }
                    Rectangle {
                        parent: listing
                        z: 3
                        anchors.fill: parent
                        visible: fileDrop.showingTarget && fileDrop.folderRow === -1
                        color: "transparent"
                        border.width: 2
                        border.color: theme.tokens.colors.focus
                        Label {
                            anchors.right: parent.right
                            anchors.top: parent.top
                            anchors.margins: 8
                            visible: fileDrop.mode === "move"
                            text: "Move"
                            color: theme.tokens.colors.text
                            background: Rectangle { color: theme.tokens.colors.surface }
                        }
                    }
                    ScrollBar.vertical: ScrollBar { id: gridScrollBar; z: 4 }
                    FileGridMarquee {
                        id: marquee
                        parent: listing
                        anchors.fill: parent
                        z: 2
                        enabled: listing.iconView && root.active && !browser.busy && !root.chromeBlocked
                            && !root.previewVisible && !listing.Drag.active && !fileDrop.containsDrag
                        view: listing
                        scrollBar: gridScrollBar
                        columns: listing.columnCount
                        gutter: listing.tileGutter
                        generation: browser.generation
                        selectionRevision: browser.selectionRevision
                        dragDistance: fileTasks.dragDistance
                        accent: theme.tokens.colors.focus
                        onBackgroundPressed: {
                            listing.keyboardOpen = null
                            fileOpener.cancelDefault()
                            nameJump.clear()
                            listing.forceActiveFocus(Qt.MouseFocusReason)
                        }
                        onCommitted: (generation, revision, indices, lead, modifiers) =>
                            browser.selectGridRegion(generation, revision, indices, lead, modifiers)
                    }
                    TapHandler {
                        parent: listing
                        acceptedButtons: Qt.LeftButton
                        onTapped: point => {
                            const p = listing.contentItem.mapFromItem(null, point.scenePosition)
                            if (listing.indexAt(p.x, p.y) < 0) listing.forceActiveFocus(Qt.MouseFocusReason)
                        }
                    }
                    TapHandler {
                        parent: listing
                        acceptedButtons: Qt.RightButton
                        property int pressGeneration: -1
                        onPressedChanged: if (pressed) pressGeneration = browser.generation
                        onTapped: point => {
                            if (pressGeneration !== browser.generation) return
                            // A Flickable can deliver handler positions in its scrolled content coordinates.
                            const contentPoint = listing.contentItem.mapFromItem(null, point.scenePosition)
                            const viewportPoint = listing.mapFromItem(null, point.scenePosition)
                            fileMenu.openAt(listing.indexAt(contentPoint.x, contentPoint.y), viewportPoint)
                        }
                    }
                    Keys.onDownPressed: event => { nameJump.clear(); listing.moveVertically(1, event.modifiers); event.accepted = true; }
                    Keys.onUpPressed: event => { nameJump.clear(); listing.moveVertically(-1, event.modifiers); event.accepted = true; }
                    Keys.onLeftPressed: event => listing.moveHorizontally(-1, event)
                    Keys.onRightPressed: event => listing.moveHorizontally(1, event)
                    Keys.onPressed: event => {
                        if (event.key === Qt.Key_Menu || (event.key === Qt.Key_F10 && event.modifiers === Qt.ShiftModifier)) {
                            if (!event.isAutoRepeat) {
                                const index = browser.selectedRow
                                const view = index < 0 ? null : listing.itemAtIndex(index)
                                const point = view ? view.mapToItem(listing, Math.min(28, view.width / 2), view.height / 2)
                                                   : Qt.point(16, 16)
                                fileMenu.openAt(index, Qt.point(point.x, Math.max(0, Math.min(point.y, listing.height))))
                            }
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                            event.accepted = true
                            if (!event.isAutoRepeat) {
                                const row = browser.selectedRow
                                keyboardOpen = {
                                    key: event.key, generation: browser.generation, row: row,
                                    handle: fileOpener.beginDefault(row, fileOpener.inputReceipt())
                                }
                            }
                        }
                        else if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                            listing.navigateRows(event.key === Qt.Key_Home ? -count : count, event.modifiers)
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown) {
                            const rowsPerPage = Math.max(1, Math.floor(height / rowHeight)) * columnCount
                            listing.navigateRows(event.key === Qt.Key_PageUp ? -rowsPerPage : rowsPerPage,
                                                 event.modifiers)
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_A && (event.modifiers & Qt.ControlModifier)) { browser.selectAll(); event.accepted = true; }
                        else if (event.matches(StandardKey.Copy)) {
                            if (!event.isAutoRepeat) fileTasks.copyFiles()
                            event.accepted = true
                        }
                        else if (event.matches(StandardKey.Cut)) {
                            if (!event.isAutoRepeat) fileTasks.cutFiles()
                            event.accepted = true
                        }
                        else if (event.matches(StandardKey.Paste)) {
                            if (!event.isAutoRepeat) fileTasks.pasteFiles()
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_Escape) {
                            if (marquee.armed) marquee.cancel()
                            else if (root.nameFilterOpen) root.closeNameFilter(true)
                            else browser.clearSelection()
                            event.accepted = true
                        }
                        else if (nameJump.handleKey(event)) { event.accepted = true; return; }
                        else event.accepted = false;
                        nameJump.clear()
                    }
                    property var keyboardOpen: null
                    onActiveFocusChanged: {
                        if (!activeFocus && keyboardOpen) {
                            keyboardOpen = null
                            fileOpener.cancelDefault()
                        }
                    }
                    Keys.onReleased: event => {
                        if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                            event.accepted = true
                            // Address submission transfers focus before the key is released.
                            const press = keyboardOpen
                            if (event.isAutoRepeat || !press || press.key !== event.key) return
                            keyboardOpen = null
                            if (press.generation !== browser.generation || press.row !== browser.selectedRow) {
                                fileOpener.cancelDefault()
                                return
                            }
                            if (press.handle.length) fileOpener.finishDefault(press.handle, fileOpener.inputReceipt())
                            else fileOpener.activateFolder(press.row)
                        }
                    }
                    onCurrentIndexChanged: if (currentIndex >= 0) positionViewAtIndex(currentIndex, GridView.Contain)
                    delegate: ItemDelegate {
                        id: row
                        required property int index
                        required property var entryInfo
                        objectName: "file-row-" + index
                        property alias nameLabel: fileName
                        property alias typeLabel: fileType
                        property alias thumbnailImage: thumbnail
                        readonly property var detailCells: [fileName, fileType, fileModified, fileSize]
                        readonly property string kind: qsTranslate("FilesKind", entryInfo.type_label || entryInfo.kind || "")
                        readonly property string accessLabel: !entryInfo.readable ? qsTr("Not accessible")
                            : entryInfo.read_only ? qsTr("Read-only") : ""
                        FontMetrics { id: rowMetrics; font: row.font }
                        readonly property bool twoLineCaption: listing.iconView && listing.iconSize > 0
                            && !root.shortBrowser && !moveTarget
                        readonly property bool iconSelection: listing.iconView && highlighted && !theme.highContrast
                        readonly property bool accented: highlighted && listing.vividSelection
                        readonly property color metadataInk: accented ? theme.tokens.colors.onAccent : theme.tokens.colors.muted
                        property bool selectionEventsReady: false
                        readonly property bool dropTarget: fileDrop.showingTarget && fileDrop.folderRow === index
                        readonly property bool moveTarget: dropTarget && fileDrop.mode === "move"
                        width: listing.cellWidth - listing.tileGutter
                        height: listing.rowHeight - listing.tileGutter
                        Binding on topPadding { when: listing.detailedColumns || row.twoLineCaption; value: listing.iconView ? 4 : 1 }
                        Binding on bottomPadding { when: listing.detailedColumns || row.twoLineCaption; value: listing.iconView ? 2 : 1 }
                        // Keep the icon and size aligned when metadata folds below the name.
                        Binding on leftPadding { when: !listing.iconView; value: listing.columnPadding }
                        Binding on rightPadding { when: !listing.iconView; value: listing.columnPadding }
                        highlighted: marquee.preview(index, entryInfo.selected)
                        Accessible.role: Accessible.ListItem
                        Accessible.selectable: true
                        Accessible.selected: entryInfo.selected
                        Accessible.onSelectedChanged: if (selectionEventsReady && root.active)
                            selectionEvents.queue(row, entryInfo.selected)
                        Accessible.name: entryInfo.name + ", " + kind + ", " + entryInfo.size_label + (!entryInfo.readable ? qsTr(", not accessible") : (entryInfo.read_only ? qsTr(", read-only") : ""))
                        Accessible.description: (moveTarget ? qsTr("Move here. ") : "") + qsTr("Modified %1").arg(entryInfo.modified_label)
                        Accessible.onPressAction: if (root.active && !root.chromeBlocked && !root.previewVisible) selectRow()
                        Component.onCompleted: selectionEventsReady = true
                        onClicked: selectRow()
                        function selectRow() {
                            nameJump.clear()
                            browser.select(index)
                            listing.forceActiveFocus()
                        }
                        MouseArea {
                            anchors.fill: parent
                            acceptedButtons: Qt.LeftButton
                            property string activationHandle: ""
                            property bool doubleActivation: false
                            property bool preserveSelection: false
                            property bool dragAttempted: false
                            property string sourceKey: ""
                            property bool awaitingRefresh: false
                            property bool pressedDuringRefresh: false
                            readonly property bool resumeReady: awaitingRefresh && !browser.busy
                            onResumeReadyChanged: if (resumeReady) Qt.callLater(resumeDrag)
                            function resumeDrag() {
                                if (!resumeReady) return
                                awaitingRefresh = false
                                if (pressed && root.active && sourceKey && sourceKey === browser.singleDragKey(index))
                                    listing.startFileDrag(false)
                            }
                            property point pressPoint
                            property int pressGeneration
                            property int pressModifiers
                            onPressed: mouse => {
                                detailHint.dismiss()
                                nameJump.clear()
                                pressPoint = Qt.point(mouse.x, mouse.y)
                                pressGeneration = browser.generation
                                pressedDuringRefresh = browser.busy
                                pressModifiers = mouse.modifiers
                                dragAttempted = false
                                awaitingRefresh = false
                                preserveSelection = mouse.modifiers === Qt.NoModifier && row.entryInfo.selected
                                // A Shift click selects a range on release. A Shift drag
                                // starts with just the pressed row or the existing selection.
                                if (!preserveSelection && mouse.modifiers !== Qt.ShiftModifier)
                                    browser.pick(index,mouse.modifiers)
                                listing.forceActiveFocus()
                                sourceKey = mouse.modifiers === Qt.NoModifier ? browser.singleDragKey(index) : ""
                                activationHandle = fileOpener.beginDefault(index,fileOpener.inputReceipt())
                            }
                            onPositionChanged: mouse => {
                                const moving = mouse.modifiers === Qt.ShiftModifier
                                if (!pressed || dragAttempted
                                        || (pressModifiers !== Qt.NoModifier && pressModifiers !== Qt.ShiftModifier)
                                        || (!moving && mouse.modifiers !== Qt.NoModifier)) return
                                if (Math.abs(mouse.x - pressPoint.x) + Math.abs(mouse.y - pressPoint.y)
                                        < fileTasks.dragDistance) return
                                dragAttempted = true
                                activationHandle = ""
                                doubleActivation = false
                                fileOpener.cancelDefault()
                                if (pressedDuringRefresh || browser.busy || pressGeneration !== browser.generation) {
                                    // Never transfer a move or a changed selection across a rescan.
                                    if (sourceKey && !moving) awaitingRefresh = true
                                    return
                                }
                                if (!row.entryInfo.selected) browser.pick(index, Qt.NoModifier)
                                listing.startFileDrag(moving)
                            }
                            onClicked: mouse => { listing.forceActiveFocus(); }
                            onDoubleClicked: mouse => { doubleActivation = true; mouse.accepted = false; }
                            onReleased: mouse => {
                                awaitingRefresh = false
                                const original = activationHandle; activationHandle = ""
                                if (!dragAttempted && (preserveSelection || pressModifiers === Qt.ShiftModifier) && containsMouse
                                        && pressGeneration === browser.generation)
                                    browser.pick(index, pressModifiers)
                                if (!dragAttempted && doubleActivation && containsMouse) {
                                    if (original.length) fileOpener.finishDefault(original,fileOpener.inputReceipt())
                                    else fileOpener.activateFolder(index)
                                } else fileOpener.cancelDefault()
                                doubleActivation = false
                            }
                            onCanceled: { awaitingRefresh = false; activationHandle = ""; doubleActivation = false; fileOpener.cancelDefault(); }
                        }
                        background: Rectangle {
                            anchors.fill: parent
                            anchors.leftMargin: listing.roundedRows ? 3 : 0
                            anchors.rightMargin: anchors.leftMargin
                            color: row.iconSelection ? "transparent"
                                : row.accented ? theme.tokens.colors.accent : row.highlighted ? root.passiveSelection
                                : row.hovered && !listingScroll.active && !listing.moving ? theme.tokens.colors.sidebar
                                : !listing.bandedRows ? "transparent"
                                : row.index % 2 ? listing.alternateRow : listing.listBase
                            border.width: row.dropTarget || (!row.accented && (row.visualFocus
                                || (listing.activeFocus && browser.selectedRow === row.index))) ? 2 : 0
                            border.color: theme.tokens.colors.focus
                            radius: listing.iconView ? 8 : listing.roundedRows ? 6 : 0
                            // Neighbours may be outside the delegate cache. Query only
                            // adjacent indices, even for a Select All in a large folder.
                            function joins(index) {
                                if (!row.highlighted || !listing.roundedRows || index < 0 || index >= listing.count)
                                    return false
                                const revision = browser.selectionRevision
                                return marquee.preview(index, browser.rowSelected(index))
                            }
                            topLeftRadius: joins(row.index - 1) ? 0 : radius
                            topRightRadius: topLeftRadius
                            bottomLeftRadius: joins(row.index + 1) ? 0 : radius
                            bottomRightRadius: bottomLeftRadius
                        }
                        contentItem: GridLayout {
                            id: rowColumns
                            // Text draws the metadata while the row publishes its accessible strings.
                            columnSpacing: listing.columnGap
                            rowSpacing: row.twoLineCaption ? 4 : 2
                            Item {
                                Layout.row: 0
                                Layout.column: 0
                                Layout.alignment: listing.iconView ? Qt.AlignHCenter : Qt.AlignVCenter
                                id: entryArtwork
                                Layout.preferredWidth: listing.iconView ? listing.iconWidth : listing.listIconWidth
                                Layout.preferredHeight: listing.iconView ? listing.iconWidth + (root.shortBrowser ? 1 : 2)
                                                                        : (root.shortBrowser ? 20 : listing.detailedColumns ? 22 : 29)
                                Rectangle {
                                    visible: row.iconSelection
                                    anchors.fill: parent
                                    anchors.margins: root.shortBrowser ? -1 : row.twoLineCaption ? -2 : -3
                                    radius: 6
                                    color: theme.scheme === "dark" ? "#36ffffff" : "#21000000"
                                    Accessible.ignored: true
                                }
                                // Keep the folder tab distinct against a blue selection.
                                Loader {
                                    active: row.accented && !listing.iconView && row.entryInfo.directory
                                        && !thumbnail.visible && !theme.highContrast
                                    anchors.centerIn: parent
                                    sourceComponent: Shapes.Shape {
                                        width: 18
                                        height: 18
                                        scale: Math.min(entryArtwork.width, entryArtwork.height) / 18
                                        opacity: theme.scheme === "dark" ? 0.72 : 0.48
                                        Shapes.ShapePath {
                                            strokeColor: "transparent"
                                            fillColor: theme.tokens.colors.onAccent
                                            PathSvg { path: "M0 4 Q0 1 3 1 H6 Q7 1 8 2 L9 3 H15 Q18 3 18 6 V14 Q18 17 15 17 H3 Q0 17 0 14 Z" }
                                        }
                                    }
                                }
                                Luma.PlatformIcon {
                                    anchors.fill: parent
                                    source: row.entryInfo.directory ? "../ui/icons/folder.png"
                                        : row.entryInfo.artwork ? "../ui/icons/document-" + row.entryInfo.artwork + ".svg"
                                        : "../ui/icons/document.png"
                                    visible: !thumbnail.visible
                                    Accessible.ignored: true
                                }
                                Image {
                                    id: thumbnail
                                    anchors.fill: parent
                                    source: listing.thumbnailsEnabled && row.entryInfo.thumbnailKey
                                        ? fileThumbnails.source(row.entryInfo.thumbnailKey, fileThumbnails.revision) : ""
                                    visible: status === Image.Ready
                                    fillMode: Image.PreserveAspectFit
                                    cache: false
                                    Accessible.ignored: true
                                }
                                Rectangle {
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    visible: row.entryInfo.link
                                    width: linkBadge.implicitWidth
                                    height: linkBadge.implicitHeight
                                    color: theme.tokens.colors.surface
                                    radius: 3
                                    Text {
                                        id: linkBadge
                                        text: row.entryInfo.unavailable ? "!" : "↗"
                                        font.family: row.font.family
                                        font.pixelSize: row.font.pixelSize
                                        font.bold: true
                                        color: theme.tokens.colors.text
                                        Accessible.ignored: true
                                    }
                                }
                            }
                            GridLayout {
                                id: fileNameStack
                                // Reserve the second line on all tiles so the artwork never jumps.
                                Layout.preferredHeight: row.twoLineCaption ? 2 * Math.ceil(rowMetrics.height) : -1
                                columns: listing.detailedColumns ? 2 : 1
                                Layout.row: listing.iconView ? 1 : 0
                                Layout.column: listing.iconView ? 0 : 1
                                Layout.fillWidth: true
                                rowSpacing: 1
                                columnSpacing: 6
                                Text {
                                    id: fileName
                                    Layout.alignment: row.twoLineCaption ? Qt.AlignTop : Qt.AlignVCenter
                                    DetailHover {}
                                    Layout.fillWidth: true
                                    text: row.entryInfo.name
                                    textFormat: Text.PlainText
                                    font: row.font
                                    // Keep the extension visible when two lines are insufficient.
                                    wrapMode: {
                                        if (!row.twoLineCaption) return Text.NoWrap
                                        const limit = row.availableWidth
                                        const extent = rowMetrics.advanceWidth(text)
                                        if (extent <= limit || extent > 2 * limit + rowMetrics.advanceWidth(" "))
                                            return Text.NoWrap
                                        return browser.fitsIconCaption(text, font, limit) ? Text.WordWrap : Text.NoWrap
                                    }
                                    elide: Text.ElideMiddle
                                    horizontalAlignment: listing.iconView ? Text.AlignHCenter : Text.AlignLeft
                                    color: row.accented ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                    Rectangle {
                                        visible: row.iconSelection
                                        z: -1
                                        anchors.centerIn: parent
                                        width: Math.min(parent.width, parent.contentWidth) + 8
                                        height: parent.contentHeight + (root.shortBrowser ? 0 : 3)
                                        radius: 5
                                        color: row.accented ? theme.tokens.colors.accent : root.passiveSelection
                                        Accessible.ignored: true
                                    }
                                    Accessible.ignored: true
                                }
                                Text {
                                    visible: listing.detailedColumns && text.length > 0
                                    // The column header is sized independently of this row.
                                    // Feeding the stack width back into its child invalidates the grid.
                                    Layout.maximumWidth: Math.floor(sortNameColumn.availableWidth * 0.45)
                                    text: row.moveTarget ? qsTr("Move") : row.accessLabel
                                    textFormat: Text.PlainText
                                    elide: Text.ElideRight
                                    font.family: row.font.family
                                    font.pixelSize: theme.tokens.font.caption
                                    color: row.metadataInk
                                    Accessible.ignored: true
                                }
                            }
                            Text {
                                id: fileType
                                DetailHover {}
                                parent: listing.detailedColumns ? rowColumns : fileNameStack
                                Layout.row: listing.detailedColumns ? 0 : 1
                                Layout.column: listing.detailedColumns ? 2 : 0
                                Layout.fillWidth: !listing.detailedColumns
                                Layout.preferredWidth: listing.detailedColumns ? listing.kindColumnWidth : -1
                                visible: !root.shortBrowser && !listing.iconView
                                text: listing.detailedColumns || !row.accessLabel ? row.kind : row.kind + " · " + row.accessLabel
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                font.family: row.font.family
                                font.pixelSize: listing.detailedColumns ? row.font.pixelSize : theme.tokens.font.caption
                                color: row.metadataInk
                                Accessible.ignored: true
                            }
                            Text {
                                id: fileModified
                                DetailHover { label: fileModified.fullLabel }
                                Layout.row: 0
                                Layout.column: listing.detailedColumns ? 3 : 2
                                Layout.preferredWidth: listing.detailedColumns ? listing.modifiedColumnWidth : -1
                                visible: !listing.iconView && root.width >= 760
                                // Fit against the assigned column, independent of the text's implicit width.
                                // Double-click sizing and accessibility still use the complete timestamp.
                                readonly property string fullLabel: visible
                                    ? fileDate.label(row.entryInfo.modifiedMs, row.entryInfo.modified_label) : ""
                                text: listing.detailedColumns && rowMetrics.advanceWidth(fullLabel) > listing.modifiedColumnWidth
                                    ? fileDate.compactLabel(row.entryInfo.modifiedMs, row.entryInfo.modified_label)
                                    : fullLabel
                                elide: Text.ElideRight
                                font: row.font
                                color: row.metadataInk
                                Accessible.ignored: true
                            }
                            Text {
                                Layout.row: listing.iconView ? 2 : 0
                                Layout.column: listing.iconView ? 0 : 3
                                Layout.alignment: listing.iconView ? Qt.AlignHCenter : Qt.AlignVCenter
                                visible: row.moveTarget && !listing.detailedColumns
                                text: "Move"
                                font: row.font
                                color: row.accented && !listing.iconView ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                Accessible.ignored: true
                            }
                            Text {
                                id: fileSize
                                Layout.row: 0
                                Layout.column: 4
                                visible: !listing.iconView
                                Layout.preferredWidth: listing.detailedColumns ? listing.sizeColumnWidth : 70
                                text: row.entryInfo.size_label
                                elide: Text.ElideRight
                                font: row.font
                                horizontalAlignment: Text.AlignRight
                                color: row.metadataInk
                                Accessible.ignored: true
                            }
                        }
                    }
                    Column {
                        parent: listing
                        anchors.centerIn: parent
                        width: Math.max(0, listing.width - 16)
                        visible: listing.count === 0 && !browser.error && (!browser.busy || root.shortBrowser)
                        spacing: 10
                        Image {
                            id: emptyFolderArt
                            anchors.horizontalCenter: parent.horizontalCenter
                            visible: !root.shortBrowser && !browser.busy && listing.height >= 144 && parent.width >= 160
                            width: 72
                            height: width
                            source: visible ? "../ui/icons/folder.png" : ""
                            mipmap: true
                            Accessible.ignored: true
                            Item {
                                visible: browser.nameFilter.length > 0
                                x: 40
                                y: 36
                                width: 32
                                height: width
                                Rectangle {
                                    x: 18
                                    y: 18
                                    width: 18
                                    height: 5
                                    radius: 2.5
                                    transformOrigin: Item.Left
                                    rotation: 45
                                    color: theme.tokens.colors.text
                                }
                                Rectangle {
                                    width: 25
                                    height: width
                                    radius: width / 2
                                    color: theme.tokens.colors.window
                                    border.color: theme.tokens.colors.text
                                    border.width: 3
                                }
                            }
                        }
                        Label {
                            id: emptyListingStatus
                            width: parent.width
                            horizontalAlignment: Text.AlignHCenter
                            elide: Text.ElideRight
                            text: browser.busy ? qsTr("Loading…") : browser.nameFilter.length > 0
                                ? qsTr("No matching names") : qsTr("This folder is empty")
                            color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.muted
                            font.weight: emptyFolderArt.visible ? Font.DemiBold : Font.Normal
                        }
                    }
                }
                // Saving a width can clear or raise a warning. Keep the
                // dividers and first row in place between pointer gestures.
                ListingWarning { text: fileWindows.viewWarning }
                Item {
                    id: bottomTrail
                    Rectangle {
                        anchors.fill: parent
                        visible: listing.detailedColumns && !theme.highContrast
                        gradient: Gradient {
                            GradientStop { position: 0; color: listing.listBase }
                            GradientStop { position: 1; color: theme.tokens.colors.window }
                        }
                    }
                    Layout.fillWidth: true
                    visible: root.showPathBar && !root.shortBrowser && !chrome.tabbedNavigation
                    implicitHeight: 30
                }
                Flickable {
                    id: breadcrumbs
                    parent: chrome.tabbedNavigation ? inlineTrail : bottomTrail
                    // Keep the inline spacer so the navigation tools stay under the pointer.
                    visible: root.showPathBar
                    onVisibleChanged: {
                        if (visible) Qt.callLater(updateViewport)
                        else cancelFlick()
                    }
                    anchors.fill: parent
                    Rectangle {
                        parent: breadcrumbs
                        visible: !chrome.tabbedNavigation
                        width: parent.width
                        height: 1
                        color: theme.tokens.colors.border
                        opacity: theme.highContrast ? 1 : listing.detailedColumns ? 0.3 : 0.55
                    }
                    // Park the home segment at the left edge on short paths. Ancestors
                    // remain reachable by scrolling, tabbing or dragging the trail.
                    property real homeOffset: 0
                    contentWidth: Math.max(trail.implicitWidth, homeOffset + width)
                    readonly property real endX: Math.max(0, contentWidth - width)
                    clip: true
                    boundsBehavior: Flickable.StopAtBounds
                    function scrollTo(x) {
                        cancelFlick()
                        contentX = Math.max(0, Math.min(x, endX))
                    }
                    function reveal(button) {
                        const right = button.x + button.width
                        const nextX = button.x < contentX ? button.x : Math.max(contentX, right - width)
                        if (nextX !== contentX)
                            scrollTo(nextX)
                    }
                    function updateViewport() {
                        const home = trail.children.find(child => child.crumbEntry?.home)
                        homeOffset = home ? home.x : 0
                        const focused = root.activeFocusItem
                        if (focused && focused.parent === trail)
                            reveal(focused)
                        else
                            scrollTo(endX)
                    }
                    onContentWidthChanged: Qt.callLater(updateViewport)
                    onWidthChanged: Qt.callLater(updateViewport)
                    Connections {
                        target: browser
                        function onPathChanged() { Qt.callLater(breadcrumbs.updateViewport) }
                    }
                    WheelHandler {
                        target: null
                        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                        onWheel: event => {
                            if (!breadcrumbs.endX || event.pixelDelta.x || event.angleDelta.x) {
                                event.accepted = false
                                return
                            }
                            const delta = event.pixelDelta.y
                                || event.angleDelta.y / 120 * Qt.styleHints.wheelScrollLines * breadcrumbs.height
                            if (delta)
                                breadcrumbs.scrollTo(breadcrumbs.contentX - delta)
                            else
                                event.accepted = false
                        }
                    }
                    Row {
                        id: trail
                        y: Math.round((breadcrumbs.height - height) / 2)
                        Repeater {
                            model: browser.crumbModel
                            ToolButton {
                                id: crumbButton
                                hoverEnabled: true
                                implicitHeight: Math.min(28, breadcrumbs.height)
                                background: ToolbarFeedback { button: crumbButton }
                                objectName: "crumb-" + crumbEntry.depth
                                required property var crumbEntry
                                // Reposition before paint when a resize changes ancestor widths.
                                onXChanged: if (crumbEntry?.home) breadcrumbs.updateViewport()
                                property bool pathChangedDuringPress: false
                                readonly property string dropMode: crumbDrop.showingTarget ? crumbDrop.mode : ""
                                text: crumbEntry.home ? qsTr("Home") : crumbEntry.label === "/" ? qsTr("Filesystem") : crumbEntry.label
                                // Use the actual path bar width, including space reclaimed by hiding the sidebar.
                                readonly property bool showPlace: breadcrumbs.width >= (chrome.tabbedNavigation ? 180 : 400)
                                leftPadding: crumbEntry.depth ? (showPlace ? 20 : 16) : 8
                                // Measure the unelided path component independently of the clipped label.
                                TextMetrics {
                                    id: crumbMeasure
                                    font: crumbLabel.font
                                    text: crumbButton.text
                                }
                                width: Math.min(breadcrumbs.width, Math.ceil(crumbMeasure.advanceWidth)
                                    + leftPadding + rightPadding + crumbLabel.leftPadding)
                                PlaceSymbol {
                                    visible: crumbButton.crumbEntry.depth > 0
                                    anchors.left: parent.left
                                    anchors.leftMargin: crumbButton.showPlace ? 0 : -4
                                    anchors.verticalCenter: parent.verticalCenter
                                    location: "Disclosure"
                                    rotation: crumbButton.crumbEntry.home && breadcrumbs.contentX >= crumbButton.x ? 180 : 0
                                    ink: theme.tokens.colors.muted
                                }
                                Accessible.name: qsTr("Go to %1").arg(text)
                                onActiveFocusChanged: {
                                    if (activeFocus && focusReason !== Qt.MouseFocusReason)
                                        breadcrumbs.reveal(crumbButton)
                                }
                                Connections {
                                    target: browser
                                    enabled: crumbButton.pressed
                                    function onPathChanged() { crumbButton.pathChangedDuringPress = true }
                                }
                                onPressed: pathChangedDuringPress = false
                                onCanceled: pathChangedDuringPress = false
                                onClicked: {
                                    if (!pathChangedDuringPress) {
                                        Qt.callLater(root.focusFiles)
                                        browser.crumb(crumbEntry.depth)
                                    }
                                    pathChangedDuringPress = false
                                }
                                contentItem: Label {
                                    id: crumbLabel
                                    text: crumbButton.text
                                    leftPadding: crumbButton.showPlace ? 22 : 0
                                    verticalAlignment: Text.AlignVCenter
                                    Loader {
                                        active: crumbButton.showPlace
                                        anchors.verticalCenter: parent.verticalCenter
                                        sourceComponent: crumbButton.crumbEntry.home || !crumbButton.crumbEntry.depth
                                            || crumbButton.crumbEntry.symbol
                                            ? placeIcon : folderIcon
                                        Component {
                                            id: placeIcon
                                            PlaceSymbol {
                                                location: crumbButton.crumbEntry.home ? "Home"
                                                    : crumbButton.crumbEntry.symbol || "Filesystem"
                                                ink: theme.tokens.colors.accent
                                            }
                                        }
                                        Component {
                                            id: folderIcon
                                            Image {
                                                width: 17
                                                height: width
                                                source: "../ui/icons/folder.png"
                                                mipmap: true
                                                Accessible.ignored: true
                                            }
                                        }
                                    }
                                    textFormat: Text.PlainText
                                    color: theme.tokens.colors.text
                                    horizontalAlignment: Text.AlignHCenter
                                    elide: Text.ElideRight
                                }
                                Rectangle {
                                    anchors.fill: parent
                                    color: "transparent"
                                    border.color: theme.tokens.colors.focus
                                    border.width: 2
                                    radius: 3
                                    visible: crumbButton.dropMode.length > 0
                                }
                                Label {
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    anchors.margins: 3
                                    visible: crumbButton.dropMode === "move"
                                    text: "Move"
                                    font.pixelSize: theme.tokens.font.caption
                                    color: theme.tokens.colors.text
                                    background: Rectangle { color: theme.tokens.colors.surface }
                                }
                                FileDropArea {
                                    id: crumbDrop
                                    anchors.fill: parent
                                    destinationKind: "breadcrumb"
                                    destinationIndex: crumbButton.crumbEntry.depth
                                }
                            }
                        }
                    }
                }
                Label {
                    Layout.fillWidth: true
                    visible: root.showStatusBar && !statusFooter.inlineNotice && !root.compactWidth
                        && (!root.compactHeight || (!listing.iconView && !statusFooter.hasTaskFeedback))
                    padding: 4
                    horizontalAlignment: Text.AlignHCenter
                    font.pixelSize: theme.tokens.font.caption
                    id: listingStatus
                    text: !listing.iconView && !browser.addressPending && !browser.busy
                        ? browser.selectionSummary : root.browsingStatus
                    Accessible.description: text !== root.browsingStatus ? root.browsingStatus : ""
                    HoverHandler { id: statusHover }
                    Luma.WindowHint {
                        appearance: theme
                        y: -height - 5
                        text: root.browsingStatus
                        visible: !goPanel.visible && statusHover.hovered && browser.selectedCount === 1
                            && listingStatus.visible && listingStatus.text !== root.browsingStatus
                    }
                    textFormat: Text.PlainText
                    elide: Text.ElideMiddle
                    color: theme.tokens.colors.muted
                }
            }
        }
        GridLayout {
            id: statusFooter
            readonly property bool hasTaskFeedback: fileTasks.showProgress || !!fileTasks.taskAnnouncement
            // A short completion message replaces the counter in its existing
            // slot. Keep path drop targets stationary between consecutive drags.
            readonly property bool inlineNotice: hasTaskFeedback && !fileTasks.showProgress
                && !root.compactWidth && !root.compactHeight && !fileOpener.message
                && noticeMetrics.advanceWidth <= width && !fileTasks.taskAnnouncement.includes("\n")
            TextMetrics {
                id: noticeMetrics
                font: footerText.font
                text: fileTasks.taskAnnouncement
            }
            Layout.fillWidth: true
            // Preserve the full-width progress and Cancel controls on narrow windows.
            readonly property bool besideSidebar: chrome.unified || (!root.compactWidth && !fileTasks.showProgress)
            Layout.leftMargin: (besideSidebar ? sidebarSlot.width : 0) + Layout.rightMargin
            Layout.bottomMargin: inlineNotice ? 0 : fileTasks.showProgress ? (root.compactHeight ? 4 : 10)
                : root.compactHeight ? (besideSidebar ? 4 : 0) : 8
            Layout.rightMargin: fileTasks.showProgress ? 14 : root.compactHeight ? 8 : 12
            visible: hasTaskFeedback || !!fileOpener.message
                || (root.showStatusBar && !root.shortBrowser && !listingStatus.visible)
            columns: 3
            rowSpacing: root.compactHeight ? 0 : 3
            columnSpacing: 8
            Label {
                id: footerText
                Layout.preferredHeight: statusFooter.inlineNotice ? listingStatus.implicitHeight : -1
                horizontalAlignment: statusFooter.inlineNotice ? Text.AlignHCenter : Text.AlignLeft
                verticalAlignment: Text.AlignVCenter
                Layout.row: 0
                Layout.column: 0
                Layout.fillWidth: true
                visible: (root.showStatusBar && !listingStatus.visible) || statusFooter.hasTaskFeedback
                    || (root.compactWidth && !!fileOpener.message)
                topPadding: root.compactHeight ? 4 : 0
                bottomPadding: topPadding
                text: fileTasks.showProgress ? (fileTasks.message || fileTasks.progress)
                    : (fileTasks.taskAnnouncement || (root.compactWidth ? fileOpener.message : "") || root.browsingStatus)
                activeFocusOnTab: statusFooter.hasTaskFeedback && !fileTasks.showProgress
                Accessible.name: text
                Accessible.focusable: activeFocusOnTab
                textFormat: Text.PlainText
                wrapMode: root.compactHeight ? Text.NoWrap : Text.WordWrap
                maximumLineCount: root.compactHeight ? 1 : 2147483647
                elide: root.compactHeight ? Text.ElideRight : Text.ElideNone
                color: statusFooter.hasTaskFeedback ? theme.tokens.colors.text : theme.tokens.colors.muted
                HoverHandler { id: footerHover }
                ToolTip {
                    visible: root.compactHeight && footerHover.hovered && footerText.truncated
                    width: Math.min(480, root.width - 24)
                    contentItem: Label {
                        text: footerText.text
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        color: theme.tokens.colors.text
                    }
                }
            }
            Label {
                id: openFeedback
                Layout.row: 2
                Layout.column: 0
                Layout.columnSpan: 3
                Layout.fillWidth: true
                visible: !root.compactWidth && text.length > 0
                text: fileOpener.message
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.text
            }
            ProgressBar {
                id: taskProgress
                padding: 0
                background: Rectangle {
                    implicitHeight: 6
                    implicitWidth: 96
                    radius: height / 2
                    color: theme.tokens.colors.border
                }
                contentItem: Item {
                    implicitHeight: 6
                    Rectangle {
                        height: parent.height
                        radius: height / 2
                        color: theme.tokens.colors.accent
                        width: parent.width * (taskProgress.indeterminate ? 0.32 : taskProgress.position)
                        property real phase: 0
                        x: taskProgress.indeterminate ? (parent.width - width) * (theme.reduceMotion ? 0.5 : phase)
                            : taskProgress.mirrored ? parent.width - width : 0
                        SequentialAnimation on phase {
                            running: taskProgress.visible && taskProgress.indeterminate && !theme.reduceMotion
                            loops: Animation.Infinite
                            NumberAnimation { from: 0; to: 1; duration: 850; easing.type: Easing.InOutSine }
                            NumberAnimation { from: 1; to: 0; duration: 850; easing.type: Easing.InOutSine }
                        }
                    }
                }
                Layout.row: root.compactHeight ? 0 : 1
                Layout.column: root.compactHeight ? 1 : 0
                Layout.columnSpan: root.compactHeight ? 1 : 3
                Layout.fillWidth: !root.compactHeight
                Layout.preferredWidth: root.compactHeight ? 96 : implicitWidth
                visible: fileTasks.showProgress
                indeterminate: fileTasks.indeterminate
                value: fileTasks.fraction
                focusPolicy: Qt.TabFocus
                Accessible.name: qsTr("File task progress")
                Accessible.description: fileTasks.taskAnnouncement
            }
            Button {
                id: cancelTask
                background: Rectangle {
                    implicitWidth: 76
                    implicitHeight: 24
                    radius: height / 2
                    color: cancelTask.down ? theme.tokens.colors.selection : theme.tokens.colors.surface
                    border.width: cancelTask.visualFocus ? 2 : 1
                    border.color: cancelTask.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                }
                Layout.row: 0
                Layout.column: 2
                visible: fileTasks.showProgress
                text: "Cancel"
                Accessible.name: qsTr("Cancel file task")
                enabled: fileTasks.state !== "committing" && fileTasks.state !== "undoing" && fileTasks.state !== "recovering"
                onClicked: fileTasks.cancel()
            }
        }
    }
    Item {
        id: taskNotice
        anchors.fill: parent
        visible: false
        readonly property string status: fileTasks.taskAnnouncement
        property string publishedText: ""
        property int destinationEdits: 0
        property bool waitingForInput: false
        Accessible.role: Accessible.Notification
        Accessible.name: publishedText
        Accessible.focusable: false
        onStatusChanged: {
            waitingForInput = false
            visible = false
            if (root.active && status.length) {
                // Closing the task dialog can queue focus and selection events before a legacy notification.
                taskNoticeDelay.interval = !fileTasks.mutating && !browser.has_announcement_listener() ? 1200 : 350
                taskNoticeDelay.restart()
            } else {
                taskNoticeDelay.stop()
            }
        }
        function destinationEdited() {
            destinationEdits += 1
            legacyInputQuiet.restart()
        }
        function publishNotice() {
            if (!root.active || !status.length) return
            // Keep progress out of the same announcement stream as the final result.
            if (!fileTasks.mutating) {
                if (browser.has_announcement_listener()) {
                    footerText.Accessible.announce(status, Accessible.Polite)
                    return
                }
                if (destinationEdits >= 24 && legacyInputQuiet.running) {
                    waitingForInput = true
                    return
                }
            }
            publishedText = status
            visible = true
        }
        Timer {
            id: taskNoticeDelay
            interval: 350
            onTriggered: taskNotice.publishNotice()
        }
        Timer {
            id: legacyInputQuiet
            // A burst of path edits can keep a legacy reader echoing keys after the task settles.
            interval: 6000
            onTriggered: {
                taskNotice.destinationEdits = 0
                if (taskNotice.waitingForInput) {
                    taskNotice.waitingForInput = false
                    taskNotice.publishNotice()
                }
            }
        }
        Connections {
            target: root
            function onActiveChanged() {
                if (!root.active) {
                    taskNoticeDelay.stop()
                    taskNotice.waitingForInput = false
                    taskNotice.visible = false
                }
            }
        }
    }
    // Resizing and inserting Undo both move toolbar targets. Publish the new
    // bounds only after Qt has laid out and presented the controls.
    Connections {
        target: browser.diagnostics ? undoTask : null
        function onVisibleChanged() { uiDiagnostics.layoutPending = true }
    }
    Connections {
        target: browser.diagnostics ? root : null
        function onWidthChanged() { uiDiagnostics.layoutPending = true }
        function onHeightChanged() { uiDiagnostics.layoutPending = true }
        function onFrameSwapped() {
            if (!uiDiagnostics.layoutPending && !conflictDialog.visible) return
            uiDiagnostics.layoutPending = false
            uiDiagnostics.publish()
        }
    }

    Timer {
        id: uiDiagnostics
        interval: 80; repeat: true; running: browser.diagnostics
        property bool layoutPending: false
        onTriggered: if (!layoutPending && !conflictDialog.visible) publish()
        function box(item) {
            if (!item) return {};
            let point = item.mapToItem(root.contentItem, 0, 0);
            return {x: point.x + root.contentItem.x, y: point.y + root.contentItem.y, width: item.width, height: item.height, focused: item.activeFocus, enabled: item.enabled};
        }
        function rotatedBox(item) {
            if (!item) return {};
            const rect = item.mapToItem(root.contentItem, Qt.rect(0, 0, item.width, item.height));
            return {x: rect.x + root.contentItem.x, y: rect.y + root.contentItem.y,
                    width: rect.width, height: rect.height, focused: item.activeFocus, enabled: item.enabled};
        }
        function publish() {
            let rows = [];
            let locations = [];
            let crumbs = [];
            let tabTargets = [];
            const sortColumns = sortHeadings.visible
                ? [sortNameColumn, sortKindColumn, sortModifiedColumn, sortSizeColumn].map(button => ({
                    field: button.sortField, mark: button.orderMark, geometry: box(button)
                })) : [];
            for (let index = 0; index < tabButtons.count; ++index) {
                const item = tabButtons.itemAt(index);
                if (item) tabTargets.push({index: index, mode: item.dropMode, geometry: box(item),
                    close: item.closeControl.visible ? box(item.closeControl) : null});
            }
            let tabChoices = [];
            if (tabMenu.opened) {
                for (let index = 0; index < tabMenu.count; ++index) {
                    const item = tabMenu.itemAt(index);
                    if (item) tabChoices.push({name: item.text, path: item.tabEntry.path, checked: item.checked, geometry: box(item)});
                }
            }
            let navigationChoices = [];
            if (navigationHistory.opened) {
                for (let item of historyList.contentItem.children) {
                    if (item.modelData && item.index >= 0)
                        navigationChoices.push({index: item.index, path: item.modelData.path, geometry: box(item)});
                }
            }
            for (let item of listing.contentItem.children) {
                if (item.objectName && item.objectName.indexOf("file-row-") === 0) {
                    const thumbnail = item.thumbnailImage
                    const thumbnailBox = thumbnail.visible ? box(thumbnail) : null;
                    if (thumbnailBox) {
                        thumbnailBox.paintedWidth = thumbnail.paintedWidth;
                        thumbnailBox.paintedHeight = thumbnail.paintedHeight;
                    }
                    rows.push({index: item.index, name: item.nameLabel.text, textFormat: item.nameLabel.textFormat,
                        typeLabel: item.typeLabel.visible ? item.typeLabel.text : "",
                        nameLines: item.nameLabel.lineCount, nameBox: item.nameLabel.truncated ? box(item.nameLabel) : null,
                        typeTruncated: item.typeLabel.truncated, nameTruncated: item.nameLabel.truncated,
                        modifiedLabel: item.detailCells[2].text, modifiedTruncated: item.detailCells[2].truncated,
                        detailCells: sortHeadings.visible ? item.detailCells.map(cell => box(cell)) : [],
                        geometry: box(item), dropTarget: item.dropTarget, thumbnail: thumbnailBox});
                }
            }
            let favoriteRows = [];
            for (let item of favoriteList.contentItem.children) {
                if (item.visible && item.objectName && item.objectName.indexOf("favorite-row-") === 0)
                    favoriteRows.push({path: item.favoriteEntry.path, label: item.openButton.text, symbol: item.symbol,
                                       open: box(item.openButton), handle: box(item.dragHandle),
                                       remove: box(item.removeButton), mode: item.dropMode});
            }
            for (let row of places.contentItem.children) {
                const item = row.button
                if (item?.visible && item.objectName.indexOf("place-row-") === 0)
                    locations.push({index: item.index, path: item.modelData.path, mode: item.dropMode,
                                    labelTruncated: item.contentItem.truncated,
                                    volumeHeading: item.y > 0, geometry: box(item)});
            }
            let contextEntries = [];
            if (fileMenu.opened) {
                for (let i = 0; i < fileMenu.count; ++i) {
                    const item = fileMenu.itemAt(i)
                    if (item.visible && item.text)
                        contextEntries.push({text: item.text, geometry: box(item)})
                }
            }
            let compactActions = []
            if (actionsMenu.opened) {
                const viewport = box(actionsMenu.contentItem)
                for (let index = 0; index < actionsMenu.count; ++index) {
                    const item = actionsMenu.itemAt(index)
                    if (item.objectName && item.visible) {
                        const geometry = box(item)
                        compactActions.push({name: item.objectName, index: index, geometry: geometry,
                            inView: geometry.y >= viewport.y && geometry.y + geometry.height <= viewport.y + viewport.height})
                    }
                }
            }
            for (let item of trail.children) {
                if (item.objectName && item.objectName.indexOf("crumb-") === 0)
                    crumbs.push({depth: item.crumbEntry.depth, label: item.crumbEntry.label, mode: item.dropMode,
                                 pressed: item.pressed, geometry: box(item)});
            }
            let recoveryButtons = [];
            for (let row of historyViewport.view.contentItem.children) {
                if (row.objectName && row.objectName.indexOf("history-row-") === 0) {
                    for (let item of row.children) {
                        if (item.objectName && item.objectName.indexOf("review-recovery-") === 0 && item.visible && item.enabled)
                            recoveryButtons.push({id: row.modelData.id, geometry: box(item)});
                    }
                }
            }
            let batchButtons = [];
            for (let row of queueViewport.view.contentItem.children) {
                if (row.objectName && row.objectName.indexOf("queue-row-") === 0) {
                    for (let container of row.children) {
                        if (!container.children) continue;
                        for (let item of container.children) {
                            if (item.objectName && item.visible && item.enabled && (item.objectName.indexOf("cancel-batch-") === 0 || item.objectName.indexOf("resume-batch-") === 0 || item.objectName.indexOf("details-batch-") === 0 || item.objectName.indexOf("undo-batch-") === 0))
                                batchButtons.push({name: item.objectName, geometry: box(item)});
                        }
                    }
                }
            }
            let retryButtons = [];
            let retryLinks = [];
            let resultButtons = [];
            let trashRows = [];
            if (trashBrowser.visible) {
                for (let row of trashContents.view.contentItem.children) {
                    if (!row.objectName || row.objectName.indexOf("trash-item-") !== 0) continue;
                    const actions = row.children.find(item => item.objectName === "trash-item-actions");
                    if (!actions) continue;
                    const restore = actions.children.find(item => item.objectName === "restore-trash-" + row.modelData.id);
                    const restoreTo = actions.children.find(item => item.objectName === "restore-trash-to-" + row.modelData.id);
                    const purge = actions.children.find(item => item.objectName && item.objectName.indexOf("delete-trash-") === 0);
                    const nameRow = row.children.find(item => item.objectName === "trash-item-name");
                    const select = nameRow && nameRow.children.find(item => item.objectName === "select-trash-" + row.modelData.id);
                    trashRows.push({name: row.modelData.name, truncated: row.nameTruncated, location: row.modelData.location,
                        locationBox: box(row.locationLabel),
                        locationHint: row.locationHint.opened ? {text: row.locationHint.text,
                            truncated: row.locationHint.contentItem.truncated,
                            geometry: box(row.locationHint.contentItem)} : null,
                        deleted: row.modelData.deleted, restore: restore && restore.visible ? box(restore) : ({}),
                        restoreTo: restoreTo && restoreTo.visible ? box(restoreTo) : ({}),
                        select: select && select.visible ? box(select) : ({}), selected: !!select && select.checked,
                        purge: purge ? box(purge) : ({})});
                }
            }
            const batchView = batchDetailsViewport.view;
            for (let row of batchView.contentItem.children) {
                if (!row.objectName || row.objectName.indexOf("batch-item-") !== 0) continue;
                for (let container of row.children) {
                    for (let item of container.children) {
                        if (!item.objectName || !item.visible || !item.enabled) continue;
                        if (item.objectName.indexOf("retry-item-") === 0)
                            retryButtons.push({id: row.modelData.id, geometry: box(item)});
                        if (item.objectName.indexOf("show-retry-") === 0)
                            retryLinks.push({id: row.modelData.id, retry: row.modelData.retry_batch, geometry: box(item)});
                        if (item.objectName.indexOf("show-result-") === 0)
                            resultButtons.push({id: row.modelData.id, destination: row.modelData.destination, geometry: box(item)});
                    }
                }
            }
            const snapshot = {chrome:chrome.diagnostics(),resizeFrame:chrome.resizeFrame.diagnostics(),address: box(address), addressText: goPanel.visible ? goDestination.text : address.text, goVisible: goPanel.visible, goTitle: goTitle.text, backHintVisible: back.hintVisible, goFailure: goPanel.failure, goFeedbackBox: box(goFeedback), goChecking: goPanel.checking, goFocused: goDestination.activeFocus, goChoices: goPanel.choices,
                goRows: goPanel.visible ? goPanel.choices.map((_, i) => box(goResults.itemAtIndex(i))) : [],
                back: box(back), forward: box(forward), up: box(up),
            folderTitleIcon: chrome.headerTabs && tabButtons.count === 1,
            singleToolbar: chrome.packed, locationButton: locationButton.visible ? box(locationButton) : ({}),
            addressLabel: address.abbreviate ? browser.locationLabel : address.text,
            addressPending: browser.addressPending, addressError: browser.addressError,
            addressVisible: address.visible, nameFilterOpen: root.nameFilterOpen, nameFilterText: browser.nameFilter,
            nameFilterInput: nameFilterInput.visible ? box(nameFilterInput) : ({}), nameFilterButton: box(nameFilterButton),
            clearQuery: clearQuery.visible ? box(clearQuery) : ({}),
            nameFilterSelection: nameFilterInput.selectedText, nameFilterHovered: nameFilterButton.hovered,
            emptyFolderArtVisible: emptyFolderArt.visible,
            emptyListingText: emptyListingStatus.visible ? emptyListingStatus.text : "",
            generation: browser.generation, path: browser.path, busy: browser.busy,
            navigationHistory: navigationHistory.opened ? {backwards: navigationHistory.backwards,
                count: historyList.count, current: historyList.currentIndex, contentY: historyList.contentY,
                rows: navigationChoices, viewport: box(historyList), filter: box(historyFilter),
                query: historyFilter.text} : null,
            sidebarButton: sidebarButton.visible ? box(sidebarButton) : null, sidebarCollapsed: chrome.collapsed,
            unifiedToolbar: chrome.unified, compactWidth: root.compactWidth, shortBrowser: root.shortBrowser,
            compactPlacesButton: root.compactWidth ? box(placesButton) : ({}),
            fileActionsButton: box(actionsButton),
            compactPlacesOpen: placesDrawer.opened, compactActionsButton: root.compactWidth ? box(actionsButton) : ({}),
            fileActionsButton: box(actionsButton), trashVisible: trashBrowser.visible,
            trashPage: trashBrowser.page, trashTotal: trashBrowser.view.total || 0,
            trashLoading: trashBrowser.waiting, trashRows: trashRows,
            trashFilter: trashBrowser.visible && trashBrowser.filterOpen ? box(trashNameFilter) : ({}),
            trashFilterButton: trashBrowser.visible ? box(trashFilterButton) : ({}),
            trashFilterText: trashBrowser.nameFilter, trashAppliedFilter: trashBrowser.loadedFilter,
            trashStatus: trashBrowser.visible && trashStatus.visible ? trashStatus.text : "",
            trashViewport: trashBrowser.visible ? box(trashContents.view) : ({}),
            trashSelectedCount: trashBrowser.selection.count,
            trashRestoreSelected: trashBrowser.visible && trashRestoreSelected.visible ? box(trashRestoreSelected) : ({}),
            trashRestoreSelectedTo: trashBrowser.visible && trashRestoreSelectedTo.visible ? box(trashRestoreSelectedTo) : ({}),
            trashDeleteSelected: trashBrowser.visible && trashDeleteSelected.visible ? box(trashDeleteSelected) : ({}),
            emptyTrash: trashBrowser.visible ? box(emptyTrash) : ({}),
            emptyTrashCount: trashDelete.visible ? trashDelete.emptyCount : 0,
            trashDeleteSelectedCount: trashDelete.visible ? trashDelete.selectedCount : 0,
            trashRestoreToVisible: trashRestoreTo.visible,
            trashRestoreToAccept: trashRestoreTo.visible ? box(trashRestoreTo.standardButton(Dialog.Ok)) : ({}),
            trashRestoreToCancel: trashRestoreTo.visible ? box(trashRestoreTo.standardButton(Dialog.Cancel)) : ({}),
            trashRestoreToField: trashRestoreTo.visible ? box(trashRestoreFolder) : ({}),
            trashRestoreToBrowse: trashRestoreTo.visible ? box(trashRestoreBrowse) : ({}),
            trashRestoreToFolder: trashRestoreTo.visible ? trashRestoreFolder.text : "",
            trashDeleteVisible: trashDelete.visible, trashDeleteName: trashDelete.visible ? trashDelete.itemName : "",
            trashDeleteAccept: trashDelete.visible ? box(trashDeleteAccept) : ({}),
            trashDeleteCancel: trashDelete.visible ? box(trashDeleteCancel) : ({}),
            trashNext: trashBrowser.visible ? box(trashNext) : ({}),
            trashPrevious: trashBrowser.visible ? box(trashPrevious) : ({}),
            trashClose: trashBrowser.visible ? box(trashBrowser.standardButton(Dialog.Close)) : ({}),
            compactActionsOpen: actionsMenu.opened, compactActionsIndex: actionsMenu.currentIndex, compactActions: compactActions,
            compactActionsViewport: actionsMenu.opened ? box(actionsMenu.contentItem) : ({}),
            contextVisible: fileMenu.visible, contextRow: fileMenu.row, contextEntries: contextEntries,
            contextMoving: fileMenu.opened && fileMenu.contentItem.moving,
            contextViewport: fileMenu.opened ? box(fileMenu.contentItem) : ({}),
            propertiesVisible: propertiesDialog.visible,
            properties: propertiesDialog.visible ? propertiesDialog.snapshot : ({}),
            propertiesShowOriginal: propertiesDialog.visible && propertiesShowOriginal.visible ? box(propertiesShowOriginal) : ({}),
            propertiesClose: propertiesDialog.visible ? box(propertiesDialog.standardButton(Dialog.Close)) : ({}),
            propertiesScroll: propertiesDialog.visible ? propertiesScroll.contentY : 0,
            contextOpenArmed: defaultOpen.handle.length > 0,
            contextGeometry: fileMenu.visible ? box(fileMenu.background) : ({}),
            up: box(up), refresh: refresh.visible ? box(refresh) : {}, newTab: newTab.visible ? box(newTab) : {}, closeTab: box(closeTab), closeTabHint: closeTab.hintText, hidden: hidden.visible ? box(hidden) : {},
            reopenTab: reopenTabButton.visible ? box(reopenTabButton) : ({}),
            pathBarVisible: breadcrumbs.visible,
            trailBox: box(breadcrumbs), breadcrumbsMoving: breadcrumbs.moving || breadcrumbs.flicking, sortPopupVisible: sort.popup.visible, sort: box(sort), descending: box(descending), listing: box(listing), places: box(places),
            placesOffset: places.contentY - places.originY, placesLimit: Math.max(0, places.contentHeight - places.height),
            detailHintText: detailHint.visible ? detailHint.text : "",
            sortColumns: sortColumns, emptyBands: emptyBands.count, listBase: listing.listBase.toString(),
            favoriteToggle: box(favoriteToggle), favoriteTogglePressed: favoriteToggle.pressed,
            favoriteDisclosure: disclosure.visible ? box(disclosure) : ({}),
            favoritesCollapsed: sidebar.favoritesCollapsed,
            favoriteRows: favoriteRows, favoriteList: box(favoriteList),
            favoriteReorder: {active: favoriteList.dragging, insertion: favoriteList.insertionIndex,
                offset: favoriteList.contentY, pointX: favoriteList.dragPoint.x, pointY: favoriteList.dragPoint.y,
                marker: favoriteInsertionMarker.visible ? box(favoriteInsertionMarker) : ({})},
            favoriteOrderMenu: {opened: favoriteOrderMenu.opened, target: favoriteOrderMenu.target,
                up: box(favoriteMoveUp), down: box(favoriteMoveDown)},
            tabs: box(tabs), tabTargets: tabTargets, listingFocused: listing.activeFocus, vividSelection: listing.vividSelection,
            listingStatusBox: box(listingStatus),
            listingStatus: listingStatus.visible ? listingStatus.text : "",
            viewWarning: fileWindows.viewWarning,
            iconView: listing.iconView, iconSize: listing.iconSize, columns: listing.columnCount,
            iconSizeControl: iconSizeControl.visible ? box(iconSizeControl) : ({}),
            iconSizePopup: iconSizeControl.popup.opened,
            firstVisibleIndex: listing.firstVisibleIndex, endVisibleIndex: listing.endVisibleIndex,
            listingMoving: listing.moving,
            thumbnails: fileThumbnails.diagnostics(),
            marqueeActive: marquee.selecting,
            changeView: changeViewButton.visible ? box(changeViewButton) : ({}),
            tabReorderActive: tabs.Drag.active, tabInsertionIndex: tabs.insertionIndex,
            newWindowButton: windowButton.visible ? box(windowButton) : ({}),
            tabPicker: tabPicker.visible ? box(tabPicker) : ({}), tabMenuOpened: tabMenu.opened,
            tabSearch: tabMenu.opened ? box(tabSearch) : ({}), tabSearchText: tabSearch.text,
            tabSearchEmpty: tabMenu.opened && tabSearchEmpty.visible,
            tabContext: {opened: tabContext.opened, target: tabContext.target,
                others: box(closeOtherTabs), right: box(closeRightTabs), rightEnabled: closeRightTabs.enabled,
                close: box(closeNamedTab),
                duplicate: box(duplicateTabAction), duplicateEnabled: duplicateTabAction.enabled,
                moveExisting: moveExistingTab.visible ? box(moveExistingTab) : ({}), moveWindow: box(moveTabWindow)},
            tabMoveTargets: {opened: tabMoveTargets.opened, target: tabMoveTargets.target,
                entries: tabMoveTargets.destinations.map((item, index) => ({
                    slot: item.slot, path: item.path, geometry: box(tabMoveTargets.itemAt(index))
                }))},
            tabMenuMoving: tabMenu.opened && tabMenu.contentItem.moving,
            tabMenuViewport: tabMenu.opened ? box(tabMenu.contentItem) : ({}), tabChoices: tabChoices,
            fileDragActive: listing.Drag.active, fileDropActive: fileDrop.showingTarget,
            fileDropMode: fileDrop.showingTarget ? fileDrop.mode : "", contentY: listing.contentY,
            rowHeight: listing.rowHeight, rootActive: root.active, focusItem: root.activeFocusItem ? root.activeFocusItem.objectName : "",
            toolbarNames: [up, locationButton, sort, changeViewButton, actionsButton, queueButton, taskHistory]
                .map(control => control.Accessible.name),
            queueButton: box(queueButton), queueVisible: queueDialog.visible, batchDetailsVisible: batchDetailsDialog.visible, batchDetailsCount: batchDetailsViewport.view.count, batchButtons: batchButtons, retryButtons: retryButtons, resultButtons: resultButtons,
            batchResultPending: fileTasks.batchResultPending, batchResultError: fileTasks.batchResultError,
            batchDetailsId: batchDetailsDialog.visible ? batchDetailsDialog.detailsBatch : "",
            batchDetailsOpened: batchDetailsDialog.opened,
            retryLinks: retryLinks, retryOriginButton: retryOriginButton.visible ? box(retryOriginButton) : ({}),
            batchResultFilter: batchDetailsDialog.visible ? {
                button: box(resultsFilter), reviewOnly: batchDetailsDialog.reviewOnly,
                matches: fileTasks.batchDetails.matches || 0, ready: !fileTasks.batchDetailsLoading,
                viewport: batchDetailsViewport.visible ? box(batchDetailsViewport.view) : ({}),
                pathQuery: batchDetailsDialog.pathQuery, search: box(batchPathSearch),
                editing: batchDetailsDialog.editingPathQuery, input: box(batchPathInput)
            } : null,
            queueFrame: queueDialog.visible ? box(queueDialog.background) : ({}),
            queueClose: queueDialog.visible ? box(queueDialog.standardButton(Dialog.Close)) : ({}),
            queueScroll: queueDialog.visible ? queueViewport.scrollState : null,
            queueReadingPosition: queueDialog.visible ? queueViewport.view.readingPosition() : null,
            queueNavigation: queueDialog.visible ? {
                page: queueDialog.page, pages: queueDialog.view.pages, loading: queueDialog.view.loading,
                ids: queueDialog.view.batches.map(row => row.id), newer: box(queueNewer), older: box(queueOlder)
            } : {},
            batchDetailsFrame: batchDetailsDialog.visible ? box(batchDetailsDialog.background) : ({}),
            batchDetailsScroll: batchDetailsDialog.visible ? batchDetailsViewport.scrollState : null,
            batchDetailsReadingPosition: batchDetailsDialog.visible ? batchView.readingPosition() : null,
            batchDetailsClose: batchDetailsDialog.visible ? box(batchDetailsDialog.standardButton(Dialog.Close)) : ({}),
            batchDetailsNavigation: batchDetailsDialog.visible && batchDetailsViewport.view.count ? {
                page: batchDetailsDialog.currentPage, pages: batchDetailsDialog.pageCount,
                firstPosition: batchDetailsViewport.view.model[0].position,
                lastPosition: batchDetailsViewport.view.model[batchDetailsViewport.view.count - 1].position,
                controls: box(pageControls), label: box(detailsPageLabel),
                first: box(detailsFirst), previous: box(detailsPrevious), next: box(detailsNext), last: box(detailsLast)
            } : {},
            selectedRows: browser.selectedRows, newFolderTask: box(newFolderTask),
            copyFiles: {enabled: copyFilesAction.enabled}, cutFiles: {enabled: cutFilesAction.enabled},
            pasteFiles: {enabled: pasteFilesAction.enabled},
            undoReservedWidth: undoPlaceholder.visible ? undoPlaceholder.width : 0,
            undoTask: box(undoTask), undoTaskVisible: undoTask.visible, taskHistory: box(taskHistory), cancelTask: box(cancelTask),
            taskFeedbackVisible: statusFooter.hasTaskFeedback,
            taskProgressVisible: taskProgress.visible, taskCancelVisible: cancelTask.visible,
            openFeedbackGeometry: openFeedback.visible ? box(openFeedback) : ({}),
            openFeedbackText: openFeedback.visible ? openFeedback.text : "",
            historyVisible: historyDialog.visible, historyCount: historyViewport.view.count, recoveryButtons: recoveryButtons,
            historyPage: historyDialog.currentPage, historyPages: historyDialog.view.pages,
            historyNewer: box(historyNewer), historyOlder: box(historyOlder),
            historyClose: box(historyDialog.standardButton(Dialog.Close)),
            historyScroll: historyDialog.visible ? historyViewport.scrollState : null,
            historyReadingPosition: historyDialog.visible ? historyViewport.view.readingPosition() : null,
            closeTaskVisible: closeTask.visible, closeTaskYes: box(closeTask.standardButton(Dialog.Yes)), closeTaskNo: box(closeTask.standardButton(Dialog.No)),
            closeTaskFrame: closeTask.visible ? box(closeTask.background) : ({}),
            closeConflict: box(closeConflict), recoveryVisible: recoveryDialog.visible, recoveryAccept: box(recoveryDialog.standardButton(Dialog.Ok)), recoveryReject: box(recoveryDialog.standardButton(Dialog.Cancel)),
            recoveryPlan: fileTasks.recoveryPlan,
            operationVisible: operationDialog.visible, operationOpening: operationOpening, operationKind: operationDialog.operation, operationAccept: box(operationDialog.standardButton(Dialog.Ok)), destination: box(destination), destinationText: destination.text,
            batchRenameVisible: batchRenameDialog.visible,
            batchRenameMethod: batchRenameDialog.visible ? box(renameMethod) : ({}),
            batchRenameMethodOpen: batchRenameDialog.visible && renameMethod.popup.visible,
            batchRenameStart: renameStart.visible && batchRenameDialog.visible ? box(renameStart) : ({}),
            batchRenameFrame: batchRenameDialog.visible ? box(batchRenameDialog.background) : ({}),
            batchRenamePreviewBox: batchRenameDialog.visible ? box(renamePreview) : ({}),
            batchRenameFind: batchRenameDialog.visible ? box(renameSearch) : ({}),
            batchRenameReplacement: batchRenameDialog.visible ? box(renameReplacement) : ({}),
            batchRenameAccept: batchRenameDialog.visible ? box(batchRenameDialog.standardButton(Dialog.Ok)) : ({}),
            batchRenamePreview: batchRenameDialog.visible ? batchRenameDialog.preview : ({}),
            operationFrame: operationDialog.visible ? box(operationDialog.background) : ({}),
            operationCancel: operationDialog.visible ? box(operationDialog.standardButton(Dialog.Cancel)) : ({}),
            operationHeading: operationDialog.shortPanel ? operationDialog.shortHeading : operationDialog.title,
            destinationSelection: destination.selectedText,
            conflictVisible: conflictDialog.visible, keepBoth: box(keepBoth), replaceTask: box(replaceTask), skipTask: box(skipTask), cancelConflict: box(cancelConflict),
            conflictOpened: conflictDialog.opened,
            conflictFrame: conflictDialog.visible ? box(conflictDialog.background) : ({}),
            conflictViewport: conflictDialog.visible ? box(conflictScroll) : ({}),
            conflictScrollOffset: conflictDialog.visible ? conflictScroll.contentY - conflictScroll.originY : 0,
            conflictItemId: conflictDialog.opened ? fileTasks.conflictItemId : "",
            conflictApplyRemaining: applyRemaining.visible ? box(applyRemaining) : null,
            conflictApplyRemainingChecked: applyRemaining.checked,
            visibleRows: rows, visiblePlaces: locations, crumbs: crumbs}
            browser.recordUi(Object.assign(snapshot, root.previewPanel
                ? root.previewPanel.diagnostics(box, rotatedBox)
                : {previewVisible: false, previewOpened: false}))
        }
    }
}
