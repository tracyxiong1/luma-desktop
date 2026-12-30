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
    readonly property bool showingTrash: trashPanel !== null && trashPanel.dialog.visible
    onShowingTrashChanged: fileWindows.setTrashVisible(browser, showingTrash)
    property QtObject popupForAddress: null
    property bool nameFilterOpen: browser.nameFilter.length > 0
    readonly property string browsingStatus: folderSearch.active ? searchResults.status
        : browser.addressPending ? qsTr("Finding path…")
        : browser.busy ? qsTr("Loading…") : browser.status
    readonly property bool taskDialogOpen: operationDialog.visible || conflictDialog.visible || closeTask.visible
        || historyDialog.visible || recoveryDialog.visible || queueDialog.visible || batchDetailsDialog.visible
        || batchRenameDialog.visible || showingTrash
    readonly property bool chromeBlocked: goPanel.visible || taskDialogOpen || propertiesDialog.visible || fileMenu.visible
        || tabMenu.visible || navigationHistory.visible
    // Project roles only. In particular, don't expose the contents of editors or the preview.
    readonly property string collaborationModal: conflictDialog.visible ? "conflict"
        : operationDialog.visible ? operationDialog.operation
        : closeTask.visible ? "close_task" : historyDialog.visible ? "history"
        : recoveryDialog.visible ? "recovery" : queueDialog.visible ? "queue"
        : batchDetailsDialog.visible ? "batch_details" : batchRenameDialog.visible ? "batch_rename"
        : showingTrash ? "trash" : propertiesDialog.visible ? "properties"
        : goPanel.visible ? "go_to_folder" : previewVisible ? "preview"
        : fileMenu.visible || tabMenu.visible || navigationHistory.visible || actionsMenu.visible ? "menu" : ""
    readonly property string collaborationFocus: destination.activeFocus ? "destination"
        : goDestination.activeFocus ? "go_to_folder" : nameFilterInput.activeFocus ? "filter"
        : address.activeFocus ? "address" : listing.activeFocus ? "listing"
        : tabs.focusedTab !== null ? "tab" : collaborationModal || (activeFocusItem ? "control" : "none")
    readonly property string collaborationNameError: !operationDialog.visible || operationDialog.validDestination
        ? "" : operationDialog.validName ? "unchanged" : "invalid_name"
    // F2 initially selects only the stem. A full-name replacement verifies
    // Ctrl+A without changing the default selection for interactive users.
    readonly property var collaborationEntry: destination.activeFocus ? destination : address.activeFocus ? address : null
    readonly property bool canSearch: active && !chromeBlocked && !root.previewVisible
        && !listing.Drag.active && !fileDrop.containsDrag && !tabs.Drag.active && !marquee.armed
    readonly property bool canChangeView: canSearch && !folderSearch.active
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
        if (active && placesDrawer.resumeOnActivation && !placesDrawer.visible)
            Qt.callLater(placesDrawer.restoreBrowsing)
        if (active && startInTrash) {
            Qt.callLater(function() {
                if (!root.active || !root.startInTrash) return
                root.startInTrash = false
                root.openTrash()
            })
        } else if (active) {
            if (trashPanel) Qt.callLater(trashPanel.dialog.prepareStartupReview)
        } else {
            popupForAddress = null
            fileMenu.close()
            tabMenu.close()
            favoriteOrderMenu.close()
            favoriteList.cancelReorder()
            navigationHistory.close()
            iconSizeControl.popup.close()
            actionsMenu.close()
            if (placesDrawer.opened) placesDrawer.resumeOnActivation = true
            placesDrawer.close()
            filePreview.cancelCopy()
            filePreview.pauseAnimation()
        }
    }
    onVisibleChanged: if (visible) fitToOutput()
    Connections { target: folderSearch; function onLocated() { Qt.callLater(root.focusFiles) } }
    function focusFiles() {
        if (folderSearch.active) searchResults.focusResults()
        else listing.forceActiveFocus(Qt.OtherFocusReason)
    }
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
        trashPanel.dialog.close()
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
        folderSearch.close()
        nameFilterOpen = false
        browser.setNameFilter("")
        if (restoreFocus) focusFiles()
    }
    function searchSubfolders(include) {
        if (include) folderSearch.start()
        else folderSearch.close()
        nameFilterInput.forceActiveFocus(Qt.OtherFocusReason)
    }
    function changeView(mode, fromMenu = false) {
        if (fromMenu ? !menuAvailable : !canChangeView) return
        fileWindows.setViewMode(mode)
        Qt.callLater(root.focusFiles)
    }
    function changeIconSize(size) {
        if (!canChangeView || !fileWindows.iconView) return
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
    component ToolbarFeedback: Luma.ToolbarFeedback {
        appearance: theme
        grouped: chrome.headerTabs && !theme.highContrast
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
    component ToolbarPicker: ToolbarComboBox {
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
            ToolbarGlyph {
                visible: picker.symbolOnly
                anchors.centerIn: parent
                ink: picker.palette.buttonText
                cutout: theme.tokens.colors.panel
                symbol: !picker.sizePicker ? "sortPicker" : picker.currentIndex === 0 ? "sizeSmall"
                    : picker.currentIndex === 2 ? "sizeLarge" : "sizeMedium"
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
                    if (inputMethodComposing) return Luma.TextCommands.handle(historyFilter, event)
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
                    default: return Luma.TextCommands.handle(historyFilter, event)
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
        else if (!root.shortBrowser && index >= 0) {
            tabRow.forceLayout()
            tabs.focusTab(index)
            tabs.revealCurrent()
        } else root.focusFiles()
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
            id: moveTabFirst
            text: qsTr("Move Tab to Start")
            enabled: tabContext.current && tabContext.target !== tabContext.order[0]
            onTriggered: if (tabContext.current) browser.moveTabBefore(tabContext.target, tabContext.order[0])
        }
        TabContextAction {
            id: moveTabLast
            text: qsTr("Move Tab to End")
            enabled: tabContext.current && tabContext.target !== tabContext.order[tabContext.order.length - 1]
            onTriggered: if (tabContext.current) browser.moveTabBefore(tabContext.target, 0)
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
            text: qsTr("Open Folder")
            hint: "Ctrl+Down"
            included: fileMenu.actions.folder === true && !fileMenu.backgroundMenu
            enabled: fileMenu.actions.readable === true
            onTriggered: if (fileMenu.current()) fileOpener.activateFolder(fileMenu.row)
        }
        FileActionRow {
            text: qsTr("Open in New Tab")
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
            text: qsTr("Open")
            hint: "Ctrl+O"
            included: fileMenu.actions.openWith === true && !fileMenu.backgroundMenu
        }
        FileActionRow {
            text: qsTr("Quick Preview")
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
            text: qsTr("Copy")
            hint: root.commandHint(copyFilesAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true
            onTriggered: if (fileMenu.current()) fileTasks.copyFiles()
        }
        FileActionRow {
            text: qsTr("Cut")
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
            text: qsTr("Paste Into Folder")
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
            text: trashAction.text
            hint: root.commandHint(trashAction)
            included: !fileMenu.backgroundMenu
            enabled: fileMenu.actions.transfer === true && trashAction.enabled
            onTriggered: if (fileMenu.current()) trashAction.trigger()
        }
        FileActionRow {
            text: qsTr("New Folder…")
            hint: root.commandHint(newFolderAction)
            included: fileMenu.backgroundMenu
            enabled: browser.canCreateFolder
            onTriggered: if (fileMenu.current()) root.taskDialog("mkdir")
        }
        FileActionRow {
            text: qsTr("Paste")
            hint: root.commandHint(pasteFilesAction)
            included: fileMenu.backgroundMenu
            enabled: pasteFilesAction.enabled
            onTriggered: if (fileMenu.current()) fileTasks.pasteFiles()
        }
        FileActionRow {
            text: moveHereAction.text
            hint: root.commandHint(moveHereAction)
            included: fileMenu.backgroundMenu && fileClipboard.available
            enabled: moveHereAction.enabled
            onTriggered: if (fileMenu.current()) moveHereAction.trigger()
        }
        FileActionRow {
            text: qsTr("Refresh")
            hint: "Ctrl+R"
            included: fileMenu.backgroundMenu
            onTriggered: if (fileMenu.current()) browser.refresh()
        }
        FileActionRow {
            text: fileMenu.backgroundMenu ? qsTr("Copy Folder Path") : qsTr("Copy Path")
            included: true
            onTriggered: if (fileMenu.current()) fileTasks.copyLocations(fileMenu.backgroundMenu, false)
        }
        FileActionRow {
            text: fileMenu.backgroundMenu ? qsTr("Copy Folder URL") : qsTr("Copy File URL")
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
        property var isSourceRow: function(drag, index) { return false; }
        readonly property bool refreshingFolder: destinationKind === "row" && browser.busy
            && !!boundRow && mode.length > 0 && fileTasks.fileDropTargetCurrent(area, "row", boundRow.index)
        readonly property bool showingTarget: containsDrag && mode.length > 0
            && (destinationKind === "place" || destinationKind === "breadcrumb"
                || destinationKind === "favorite" || generation === browser.generation || refreshingFolder)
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
                const ready = !loadingRow || (refreshingFolder && index === boundRow.index)
                if (ready && mode.length) drag.accept(Qt.CopyAction)
                else drag.accepted = false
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
                // Keep the Wayland offer alive over the source row. A fast
                // release on the next folder can precede its accept message.
                // clearTarget() still rejects a release on the source itself.
                if (supported && (entering || checkingTarget || isSourceRow(drag, index))) drag.accept(Qt.CopyAction)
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
            // A rescan can revoke the hovered row before the source releases.
            // Do not request a payload for a target we have already rejected.
            if (mode.length && offersCopy(drop) && fileTasks.dropFiles(area, destinationKind, indexAt(drop), drop.source || null,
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
                Keys.onPressed: event => Luma.TextCommands.handle(goDestination, event)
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
        enabled: root.canChangeView && !placesDrawer.visible && !actionsMenu.visible
        onActivated: root.locate()
    }
    Shortcut {
        sequences: ["Ctrl+Shift+G", "Meta+Shift+G"]
        enabled: root.canChangeView && !placesDrawer.visible && !actionsMenu.visible
        onActivated: root.locate(true)
    }
    Shortcut { sequences: ["Ctrl+N", "Meta+N"]; autoRepeat: false; onActivated: fileWindows.newWindow(browser) }
    Shortcut { sequences: ["Ctrl+T", "Meta+T"]; autoRepeat: false; onActivated: browser.newTab() }
    Shortcut { sequences: ["Ctrl+Shift+T", "Meta+Shift+T"]; enabled: root.canReopenTab; autoRepeat: false; onActivated: root.reopenTab(false) }
    Shortcut { sequences: ["Ctrl+W", "Meta+W"]; autoRepeat: false; onActivated: root.closeCurrentTab() }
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
        sequences: ["Back", "Ctrl+[", "Meta+["]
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
        sequences: ["Forward", "Ctrl+]", "Meta+]"]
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
    Shortcut { sequences: ["Ctrl+1", "Meta+1"]; enabled: root.canChangeView; autoRepeat: false; onActivated: root.changeView("icons") }
    Shortcut { sequences: ["Ctrl+2", "Meta+2"]; enabled: root.canChangeView; autoRepeat: false; onActivated: root.changeView("list") }
    Shortcut { sequences: ["Ctrl+3", "Meta+3"]; enabled: root.canChangeView; autoRepeat: false; onActivated: root.changeView("columns") }
    Shortcut { sequences: ["Ctrl+4", "Meta+4"]; enabled: root.canChangeView; autoRepeat: false; onActivated: root.changeView("gallery") }
    Shortcut {
        sequences: ["Ctrl+F", "Meta+F"]
        enabled: root.canSearch
        autoRepeat: false
        onActivated: root.openNameFilter()
    }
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
    Shortcut { sequence: "Alt+Up"; enabled: root.canChangeView && !browser.busy; onActivated: browser.up() }
    Shortcut { sequences: ["Ctrl+R", "F5"]; onActivated: folderSearch.active ? folderSearch.start() : browser.refresh() }
    Shortcut {
        sequences: ["Ctrl+H", "Ctrl+Shift+.", "Meta+Shift+."]
        enabled: root.canChangeView
        autoRepeat: false
        onActivated: browser.setHidden(!browser.showHidden)
    }
    Shortcut {
        sequence: "Ctrl+D"
        enabled: browser.canToggleFavorite && listing.activeFocus && !root.chromeBlocked
        onActivated: browser.setCurrentFavorite(!browser.currentFavorite)
    }
    readonly property bool listShortcutEnabled: active && !folderSearch.active && listing.activeFocus && !chromeBlocked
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
    Shortcut {
        sequences: ["Ctrl+Alt+O", "Meta+Alt+O"]
        enabled: openWithAction.enabled && root.listShortcutEnabled && root.menuAvailable
        autoRepeat: false
        onActivated: openWithAction.trigger()
    }
    Shortcut {
        sequence: "Space"
        enabled: listing.activeFocus && browser.selectedCount > 0 && !filePreview.opened
        autoRepeat: false
        onActivated: {
            if (!nameJump.extendWithSpace())
                filePreview.showSelected()
        }
    }
    // Build the reader on first use and keep its settings for this window.
    property var previewPanel: null
    readonly property bool previewVisible: previewPanel !== null && previewPanel.visible
    Component { id: previewFactory; FilePreviewPanel { hostWindow: root } }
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
    FileTaskDialog {
        hostWindow: root
        id: propertiesDialog
        objectName: "file-properties"
        title: qsTr("Properties")
        regularWidth: Math.min(450, root.width - 24)
        regularHeight: Math.min(root.contentItem.height - 16,
            propertiesFields.implicitHeight + topPadding + bottomPadding + implicitFooterHeight + spacing + 2)
        padding: root.compactWidth ? theme.tokens.space.md : theme.tokens.space.xl
        header: null
        showShortHeading: false
        background: Rectangle {
            radius: theme.tokens.radius.panel
            color: theme.tokens.colors.window
            border.color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
        }
        standardButtons: Dialog.Close
        footer: DialogButtonBox {
            background: null
            padding: propertiesDialog.padding
            topPadding: 0
            delegate: Luma.ActionButton {
                appearance: theme
                primary: true
                implicitWidth: Math.max(78, contentItem.implicitWidth + 2 * horizontalPadding)
                implicitHeight: propertiesDialog.shortPanel ? 24 : 30
            }
        }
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
            hostWindow: root
            id: propertiesScroll
            objectName: "file-properties-scroll"
            body: propertiesFields
            GridLayout {
                id: propertiesFields
                width: propertiesScroll.width - (propertiesScroll.interactive ? 12 : 0)
                columns: 2
                columnSpacing: theme.tokens.space.lg
                rowSpacing: theme.tokens.space.sm
                RowLayout {
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    spacing: theme.tokens.space.md
                    visible: !propertiesDialog.shortPanel
                    Image {
                        Layout.preferredWidth: 38
                        Layout.preferredHeight: 38
                        source: propertiesDialog.snapshot.items > 1 ? "../ui/icons/files.png"
                            : propertiesDialog.snapshot.kind === "Folder" ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                        fillMode: Image.PreserveAspectFit
                        Accessible.ignored: true
                    }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 2
                        Label {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: propertiesDialog.snapshot.name || propertiesDialog.title
                            textFormat: Text.PlainText
                            font.pixelSize: theme.tokens.font.subtitle
                            font.bold: true
                            color: theme.tokens.colors.text
                            wrapMode: Text.WrapAnywhere
                        }
                        Label {
                            visible: !!propertiesDialog.snapshot.name
                            text: propertiesDialog.title
                            color: theme.tokens.colors.muted
                        }
                    }
                }
                Rectangle {
                    visible: !propertiesDialog.shortPanel
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    Layout.topMargin: theme.tokens.space.xs
                    Layout.bottomMargin: theme.tokens.space.xs
                    implicitHeight: 1
                    color: theme.tokens.colors.border
                }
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
                        if (!propertiesDialog.shortPanel) rows.shift() // Name is the heading.
                        return [].concat(...rows)
                    }
                    Label {
                        required property int index
                        required property string modelData
                        Layout.fillWidth: index % 2 === 1
                        Layout.alignment: Qt.AlignTop | (index % 2 ? Qt.AlignLeft : Qt.AlignRight)
                        Layout.maximumWidth: index % 2 ? Infinity : propertiesFields.width * 0.35
                        textFormat: Text.PlainText
                        wrapMode: Text.WrapAnywhere
                        color: index % 2 ? theme.tokens.colors.text : theme.tokens.colors.muted
                        text: modelData
                    }
                }
                Luma.ActionButton {
                    id: propertiesShowOriginal
                    appearance: theme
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
        operationDialog.renameAnchor = operation === "rename" && destination.text ? listing.renameAnchor() : null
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
        enabled: renameAction.enabled && root.listShortcutEnabled && root.menuAvailable
        autoRepeat: false
        onActivated: renameAction.trigger()
    }
    Shortcut {
        sequence: "Meta+Backspace"
        enabled: trashAction.enabled && root.listShortcutEnabled && root.menuAvailable
        autoRepeat: false
        onActivated: trashAction.trigger()
    }
    Shortcut {
        sequences: ["Ctrl+Shift+N", "Meta+Shift+N"]
        enabled: browser.canCreateFolder && !root.chromeBlocked && !root.previewVisible && !folderSearch.active
        onActivated: root.taskDialog("mkdir")
    }
    FileTaskDialog {
        hostWindow: root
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
            hostWindow: root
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
        hostWindow: root
        id: operationDialog
        // Keep the prepared draft, editor and submit path even if the view changes.
        // Never attach a pending rename to a recycled delegate.
        property var renameAnchor: null
        readonly property bool inlineRename: renaming && !!renameAnchor
            && renameAnchor.generation === browser.generation && renameAnchor.row === browser.selectedRow
            && renameAnchor.scroll === listing.contentY && renameAnchor.width === root.width
            && renameAnchor.height === root.height
        readonly property real editorHeight: Math.max(24, destination.implicitHeight, inlineRename ? renameAnchor.labelHeight + 4 : 0)
        regularHeight: inlineRename ? editorHeight + (validName ? 0 : destinationError.implicitHeight + 6)
            : Math.min(root.contentItem.height - 8, movingToTrash
                ? (header?.implicitHeight ?? 0) + operationContent.implicitHeight + footer.implicitHeight
                    + topPadding + bottomPadding + 2 * spacing : 230)
        regularWidth: inlineRename ? renameAnchor.span : Math.min(movingToTrash ? 388 : 500, root.width - 24)
        dim: !inlineRename
        padding: root.compactWidth ? theme.tokens.space.md : theme.tokens.space.xl
        background: Rectangle {
            radius: operationDialog.inlineRename ? theme.tokens.radius.small : theme.tokens.radius.panel
            color: theme.tokens.colors.window
            border.color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
        }
        Binding on x { when: operationDialog.inlineRename; value: operationDialog.renameAnchor?.left ?? 0 }
        Binding on y {
            when: operationDialog.inlineRename
            value: Math.min(root.contentItem.height - operationDialog.height,
                            Math.round((operationDialog.renameAnchor?.center ?? 0) - operationDialog.editorHeight / 2))
        }
        Binding on padding { when: operationDialog.inlineRename; value: 0 }
        // A rename can finish while the popup is hidden. Restoring the effective
        // visibility from then would hide both controls on the next operation.
        showShortHeading: !inlineRename
        property string operation: "copy"
        readonly property bool movingToTrash: operation === "trash"
        readonly property bool creatingFolder: operation === "mkdir"
        readonly property bool renaming: operation === "rename"
        readonly property bool validName: (!creatingFolder && !renaming) || fileTasks.validEntryName(destination.text)
        readonly property bool validDestination: validName && (!renaming || destination.text !== fileTasks.suggestion)
        readonly property string nameError: creatingFolder ? qsTr("Enter a folder name without a slash.")
            : qsTr("Enter a name without a slash.")
        title: creatingFolder ? qsTr("New Folder") : (movingToTrash ? qsTr("Move to Trash")
            : qsTr(operation.charAt(0).toUpperCase() + operation.slice(1)))
        shortHeading: creatingFolder || !fileTasks.draftName ? title : qsTr("%1 · %2").arg(title).arg(fileTasks.draftName)
        standardButtons: Dialog.Ok | Dialog.Cancel
        header: Label {
            visible: !operationDialog.inlineRename
            text: operationDialog.title
            textFormat: Text.PlainText
            elide: Text.ElideRight
            topPadding: operationDialog.padding
            leftPadding: operationDialog.padding
            rightPadding: operationDialog.padding
            font.weight: Font.DemiBold
            font.pixelSize: theme.tokens.font.body + 2
            color: theme.tokens.colors.text
        }
        footer: DialogButtonBox {
            visible: !operationDialog.inlineRename
            buttonLayout: DialogButtonBox.MacLayout
            padding: operationDialog.padding
            topPadding: 0
            background: null
            delegate: Luma.ActionButton {
                appearance: theme
                primary: DialogButtonBox.buttonRole === DialogButtonBox.AcceptRole
                horizontalPadding: operationDialog.shortPanel ? 4 : 12
                implicitWidth: Math.max(72, contentItem.implicitWidth + 2 * horizontalPadding)
                implicitHeight: operationDialog.shortPanel ? 24 : 29
                Keys.onReturnPressed: event => { if (!event.isAutoRepeat) click() }
                Keys.onEnterPressed: event => { if (!event.isAutoRepeat) click() }
            }
        }
        onOpened: {
            const button = standardButton(Dialog.Ok)
            button.enabled = Qt.binding(() => operationDialog.validDestination)
            button.text = creatingFolder ? qsTr("Create") : movingToTrash ? qsTr("Move to Trash") : qsTr("OK")
            standardButton(Dialog.Cancel).text = qsTr("Cancel")
            if (movingToTrash) button.forceActiveFocus(Qt.ShortcutFocusReason)
        }
        onClosed: {
            if (movingToTrash) Qt.callLater(() => {
                if (root.canChangeView && !actionsMenu.visible && !placesDrawer.visible) root.focusFiles()
            })
        }
        onAccepted: fileTasks.submit(destination.text)
        contentItem: GridLayout {
            id: operationContent
            columns: operationDialog.inlineRename || (operationDialog.shortPanel && operationDialog.operation !== "trash") ? 2 : 1
            columnSpacing: operationDialog.inlineRename ? 0 : 5
            rowSpacing: operationDialog.shortPanel ? 2 : 5
            Label {
                Layout.fillWidth: true
                visible: !operationDialog.shortPanel && !operationDialog.inlineRename
                text: fileTasks.draftName
                textFormat: Text.PlainText
                wrapMode: operationDialog.shortPanel ? Text.NoWrap : Text.WrapAnywhere
                maximumLineCount: operationDialog.shortPanel ? 1 : 3
                elide: Text.ElideMiddle
            }
            Label {
                visible: !operationDialog.inlineRename
                Layout.fillWidth: !operationDialog.shortPanel || operationDialog.operation === "trash"
                Layout.maximumWidth: operationDialog.shortPanel && operationDialog.operation !== "trash" ? 124 : Infinity
                text: operationDialog.shortPanel && !operationDialog.validName ? operationDialog.nameError
                    : operationDialog.creatingFolder ? qsTr("Folder name") : (operationDialog.operation === "trash"
                    ? qsTr("You can undo this move or put items back from the Trash.") : operationDialog.renaming
                    ? qsTr("New name") : fileTasks.draftBatch ? qsTr("Destination folder for all selected items")
                    : qsTr("Destination path, including the file name"))
                color: operationDialog.shortPanel && !operationDialog.validName ? theme.tokens.colors.errorStrong
                    : operationDialog.movingToTrash ? theme.tokens.colors.muted : palette.windowText
                wrapMode: operationDialog.shortPanel ? Text.NoWrap : Text.WordWrap
                elide: Text.ElideRight
            }
            TextField {
                id: destination
                objectName: "task-destination"
                Keys.onPressed: event => Luma.TextCommands.handle(destination, event)
                Layout.fillWidth: true
                Layout.preferredHeight: operationDialog.inlineRename ? operationDialog.editorHeight : -1
                visible: operationDialog.operation !== "trash"
                Accessible.name: operationDialog.creatingFolder ? qsTr("Folder name") : (operationDialog.renaming ? qsTr("New name") : qsTr("Task destination"))
                Accessible.description: operationDialog.validName ? fileTasks.draftName : operationDialog.nameError
                selectByMouse: true
                onTextEdited: taskNotice.destinationEdited()
                onAccepted: if (operationDialog.validDestination) operationDialog.accept()
            }
            ToolButton {
                id: renameSubmit
                visible: operationDialog.inlineRename
                enabled: operationDialog.validDestination
                opacity: enabled ? 1 : 0.45
                text: "✓"
                Accessible.name: qsTr("Rename")
                Layout.preferredWidth: 26
                Layout.preferredHeight: operationDialog.editorHeight
                padding: 0
                onClicked: operationDialog.accept()
            }
            Label {
                id: destinationError
                Layout.fillWidth: true
                Layout.columnSpan: operationDialog.inlineRename ? 2 : 1
                Layout.leftMargin: operationDialog.inlineRename ? 4 : 0
                visible: !operationDialog.shortPanel && !operationDialog.validName
                text: operationDialog.nameError
                color: theme.tokens.colors.errorStrong
                wrapMode: Text.WordWrap
                Accessible.role: Accessible.AlertMessage
            }
        }
    }
    FileTaskDialog {
        hostWindow: root
        id: conflictDialog
        regularWidth: Math.min(540, root.width - 24)
        regularHeight: Math.min(conflictContent.implicitHeight + topPadding + bottomPadding, root.contentItem.height - 8)
        padding: root.compactWidth ? theme.tokens.space.xl : theme.tokens.space.panel
        header: null
        showShortHeading: false
        background: Rectangle {
            radius: theme.tokens.radius.panel
            color: theme.tokens.colors.window
            border.color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
        }
        closePolicy: Popup.NoAutoClose
        title: (!fileTasks.conflictCanReplace ? qsTr("“%1” already exists.")
            : fileTasks.conflictCanMerge ? qsTr("Merge or replace “%1”?")
            : fileTasks.conflictOperation === "move" ? qsTr("Move here and replace “%1”?")
            : fileTasks.conflictOperation === "copy" ? qsTr("Replace “%1” with this copy?")
            : qsTr("Replace “%1”?"))
            .replace("%1", () => fileTasks.conflictName)
        readonly property string explanation: {
            if (!fileTasks.conflictCanReplace) return qsTranslate("Files", fileTasks.conflictReplaceError)
            if (!fileTasks.conflictFiles[1]?.folder)
                return qsTr("Replacing moves the existing item to the Trash. You can undo this.")
            if (fileTasks.conflictCanMerge)
                return qsTr("Save and close files in the destination first. Merge copies both folders’ contents. Replace keeps only the incoming items. Both move the old folder to the Trash.")
            const replace = qsTr("Replace moves the entire existing folder to the Trash.")
            if (fileTasks.conflictMergeError)
                return qsTranslate("Files", fileTasks.conflictMergeError) + " " + replace
            if (fileTasks.conflictOperation === "move" && fileTasks.conflictFiles[0]?.folder)
                return qsTr("Merge is available only when copying folders.") + " " + replace
            return replace
        }
        readonly property bool offerSkip: fileTasks.conflictBatch || !fileTasks.conflictCanReplace
        property var texts: null
        component ConflictAction: Luma.ActionButton {
            appearance: theme
            Layout.fillWidth: root.compactWidth
            Layout.preferredWidth: Math.max(80, implicitWidth)
            Layout.preferredHeight: 30
            Keys.onReturnPressed: event => { if (!event.isAutoRepeat) click() }
            Keys.onEnterPressed: event => { if (!event.isAutoRepeat) click() }
        }
        onOpened: {
            conflictScroll.scrollTo(conflictScroll.originY)
            if (shortPanel || conflictScroll.interactive) conflictScroll.forceActiveFocus(Qt.OtherFocusReason)
            else keepBoth.forceActiveFocus(Qt.TabFocusReason)
        }
        contentItem: ColumnLayout {
            id: conflictContent
            spacing: root.compactWidth ? theme.tokens.space.md : theme.tokens.space.control
            Keys.onEscapePressed: event => { if (!event.isAutoRepeat) fileTasks.choose("cancel", false) }
            TaskDialogScroll {
                id: conflictScroll
                hostWindow: root
                activeFocusOnTab: interactive || activeFocus
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumWidth: 0
                body: ColumnLayout {
                    parent: conflictScroll.contentItem
                    width: conflictScroll.width
                    height: implicitHeight
                    spacing: root.compactWidth ? theme.tokens.space.md : theme.tokens.space.control
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: theme.tokens.space.xl
                        Item {
                            Layout.preferredWidth: root.compactWidth ? 32 : 48
                            Layout.preferredHeight: Layout.preferredWidth
                            Layout.alignment: Qt.AlignTop
                            // Keep the layout independent of the icon's physical decode size.
                            Luma.PlatformIcon {
                                anchors.fill: parent
                                source: fileTasks.conflictFiles[1]?.folder ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                            }
                        }
                        ColumnLayout {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            spacing: theme.tokens.space.sm
                            Label {
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                text: conflictDialog.title
                                textFormat: Text.PlainText
                                font.pixelSize: theme.tokens.font.subtitle
                                font.weight: Font.DemiBold
                                wrapMode: Text.Wrap
                            }
                            Label {
                                Layout.fillWidth: true
                                text: conflictDialog.explanation
                                textFormat: Text.PlainText
                                wrapMode: Text.Wrap
                            }
                        }
                        ToolButton {
                            id: closeConflict
                            Layout.alignment: Qt.AlignTop
                            implicitWidth: 24
                            implicitHeight: 24
                            padding: 0
                            text: "×"
                            font.pixelSize: theme.tokens.font.editor
                            Accessible.name: qsTr("Close Files…")
                            onClicked: root.close()
                            Luma.WindowHint {
                                appearance: theme
                                visible: closeConflict.hovered
                                text: closeConflict.Accessible.name
                            }
                        }
                    }
                    GridLayout {
                        Layout.fillWidth: true
                        columns: root.compactWidth ? 1 : 2
                        columnSpacing: 10
                        Repeater {
                            model: fileTasks.conflictFiles
                            delegate: Frame {
                                required property int index
                                required property var modelData
                                Layout.fillWidth: true
                                Layout.preferredWidth: 1
                                Layout.minimumWidth: 0
                                Layout.fillHeight: true
                                padding: theme.tokens.space.xl
                                background: Rectangle {
                                    color: theme.tokens.colors.surface
                                    radius: theme.tokens.radius.control
                                    border.color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
                                }
                                contentItem: ColumnLayout {
                                    Label {
                                        text: index === 1 ? qsTr("Existing")
                                            : fileTasks.conflictOperation === "copy" ? qsTr("To copy")
                                            : fileTasks.conflictOperation === "move" ? qsTr("To move") : qsTr("Incoming")
                                        font.weight: Font.DemiBold
                                    }
                                    Label {
                                        Layout.fillWidth: true
                                        Layout.minimumWidth: 0
                                        text: modelData.path
                                        textFormat: Text.PlainText
                                        elide: Text.ElideMiddle
                                        HoverHandler { id: pathHover }
                                        Luma.WindowHint {
                                            appearance: theme
                                            visible: parent.truncated && pathHover.hovered
                                            text: parent.text
                                        }
                                    }
                                    Label {
                                        Layout.fillWidth: true
                                        text: modelData.details
                                        font.pixelSize: theme.tokens.font.small
                                        color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.muted
                                        wrapMode: Text.WordWrap
                                    }
                                    ScrollView {
                                        id: compareScroll
                                        visible: compareText.checked && conflictDialog.texts?.length === 2
                                        Layout.fillWidth: true
                                        Layout.fillHeight: true
                                        Layout.minimumWidth: 0
                                        Layout.preferredHeight: Math.min(6 * Math.ceil(previewMetrics.height), previewText.implicitHeight)
                                        FontMetrics { id: previewMetrics; font: previewText.font }
                                        contentWidth: availableWidth
                                        clip: true
                                        Label {
                                            id: previewText
                                            width: compareScroll.availableWidth
                                            text: conflictDialog.texts?.[index] || ""
                                            textFormat: Text.PlainText
                                            wrapMode: Text.WrapAnywhere
                                        }
                                    }
                                }
                            }
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: compareText.checked && !conflictDialog.texts?.length
                        text: conflictDialog.texts ? qsTr("Cannot compare text. A file changed or is not readable text.") : qsTr("Reading text…")
                        wrapMode: Text.WordWrap
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: fileTasks.conflictBatch
                        text: qsTr("Stop cancels the remaining items. Completed items stay in place.")
                        wrapMode: Text.WordWrap
                    }
                    CheckBox {
                        id: applyRemaining
                        Layout.fillWidth: true
                        text: fileTasks.conflictCanMerge ? qsTr("Apply to remaining conflicts of this kind (except Merge)")
                                                       : qsTr("Apply to remaining conflicts of this kind")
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
                }
            }
            GridLayout {
                // Pin actions below the details unless the entire panel needs to scroll.
                parent: conflictDialog.shortPanel ? conflictScroll.body : conflictContent
                Layout.fillWidth: true
                columns: root.compactWidth ? (conflictDialog.offerSkip || fileTasks.conflictCanMerge ? 2 : 3) : 6
                columnSpacing: theme.tokens.space.md
                rowSpacing: theme.tokens.space.md
                ToolButton {
                    id: compareText
                    Layout.columnSpan: root.compactWidth ? parent.columns : 1
                    visible: fileTasks.conflictCanPreview
                    checkable: true
                    text: checked ? qsTr("Hide text") : qsTr("Compare text")
                    contentItem: Label {
                        text: (compareText.checked ? "▾ " : "▸ ") + compareText.text
                        color: theme.tokens.colors.accent
                        verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        radius: theme.tokens.radius.small
                        color: compareText.hovered ? theme.tokens.colors.selection : "transparent"
                        border.width: compareText.visualFocus ? 2 : 0
                        border.color: theme.tokens.colors.focus
                    }
                    onCheckedChanged: {
                        conflictDialog.texts = null
                        fileTasks.previewConflict(checked)
                    }
                }
                Item { visible: !root.compactWidth; Layout.fillWidth: true }
                ConflictAction {
                    id: keepBoth
                    Layout.columnSpan: root.compactWidth && fileTasks.conflictCanMerge && conflictDialog.offerSkip ? 2 : 1
                    text: qsTr("Keep Both")
                    primary: true
                    onClicked: fileTasks.choose("keep_both", applyRemaining.checked)
                }
                ConflictAction {
                    id: mergeTask
                    visible: fileTasks.conflictCanMerge
                    enabled: visible && !applyRemaining.checked
                    opacity: enabled || theme.highContrast ? 1 : 0.55
                    text: qsTr("Merge")
                    onClicked: fileTasks.choose("merge", false)
                }
                ConflictAction {
                    id: skipTask
                    visible: conflictDialog.offerSkip
                    text: qsTr("Skip")
                    onClicked: fileTasks.choose("skip", applyRemaining.checked)
                }
                ConflictAction {
                    id: cancelConflict
                    text: qsTr("Stop")
                    Accessible.description: fileTasks.conflictBatch
                        ? qsTr("Stop cancels the remaining items. Completed items stay in place.")
                        : qsTr("Stop without changing either item.")
                    onClicked: fileTasks.choose("cancel", false)
                    Luma.WindowHint {
                        appearance: theme
                        visible: cancelConflict.hovered
                        text: cancelConflict.Accessible.description
                    }
                }
                ConflictAction {
                    id: replaceTask
                    text: qsTr("Replace")
                    enabled: fileTasks.conflictCanReplace
                    opacity: enabled || theme.highContrast ? 1 : 0.55
                    onClicked: fileTasks.choose("replace", applyRemaining.checked)
                }
            }
        }
    }
    Connections {
        target: fileTasks
        function onConflictTextReady(texts) { conflictDialog.texts = texts }
        function onChanged() {
            if (fileTasks.conflict) {
                conflictDialog.open();
            } else {
                applyRemaining.checked = false;
                compareText.checked = false;
                conflictDialog.close();
            }
        }
    }
    FileTaskDialog {
        hostWindow: root
        id: closeTask
        regularWidth: Math.min(450, root.width - 24)
        regularHeight: Math.min(124, root.contentItem.height - 8)
        title: qsTr("Cancel the file task and close?")
        standardButtons: Dialog.Yes | Dialog.No
        contentItem: TaskDialogScroll {
            hostWindow: root
            id: closeTaskScroll
            body: Label {
                parent: closeTaskScroll.contentItem
                width: closeTaskScroll.width
                text: qsTr("Files will wait for the worker to stop safely. A task already being committed may finish.")
                wrapMode: Text.WordWrap
            }
        }
        onAccepted: browser.shutdown()
    }
    FileTaskDialog {
        hostWindow: root
        id: historyDialog
        regularHeight: Math.min(450, root.contentItem.height - 24)
        title: qsTr("File task history")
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
                TaskPageButton {
                    hostWindow: root
                    id: historyNewer
                    label: qsTr("Newer")
                    symbol: "‹"
                    enabled: historyDialog.currentPage > 0 && !fileTasks.busy
                    onClicked: fileTasks.showHistoryPage(historyDialog.currentPage - 1)
                }
                Label { text: qsTr("Page %1 of %2").arg(historyDialog.currentPage + 1).arg(historyDialog.view.pages) }
                TaskPageButton {
                    hostWindow: root
                    id: historyOlder
                    label: qsTr("Older")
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
                    Label { Layout.fillWidth: true; text: qsTr(modelData.operation) + " · " + qsTr(modelData.state); textFormat: Text.PlainText }
                    Button { objectName: "review-recovery-" + modelData.id; text: qsTr("Review recovery…"); visible: modelData.can_recover; enabled: !fileTasks.busy; onClicked: fileTasks.reviewRecovery(modelData.id) }
                    Button { text: qsTr("Undo"); visible: modelData.undo; enabled: !fileTasks.busy; onClicked: fileTasks.undo(modelData.id) }
                    Label { Layout.fillWidth: true; text: modelData.source; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.fillWidth: true; text: modelData.destination; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                    Label { Layout.fillWidth: true; visible: !!modelData.message; text: qsTr(modelData.message); textFormat: Text.PlainText; wrapMode: Text.WordWrap }
                    Label { Layout.fillWidth: true; visible: !!modelData.recovery; text: modelData.recovery; textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere }
                }
            }
        }
    }
    FileTaskDialog {
        hostWindow: root
        id: recoveryDialog
        regularHeight: Math.min(430, root.height - 24)
        title: qsTr("Review file task recovery")
        standardButtons: fileTasks.recoveryPlan.can_apply ? Dialog.Ok | Dialog.Cancel : Dialog.Close
        onAccepted: fileTasks.applyRecovery()
        onRejected: fileTasks.dismissRecovery()
        contentItem: ScrollView {
            clip: true
            contentWidth: availableWidth
            ColumnLayout {
                width: parent.width
                Label { Layout.fillWidth: true; text: qsTr(fileTasks.recoveryPlan.message || ""); textFormat: Text.PlainText; wrapMode: Text.WordWrap }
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
        hostWindow: root
        id: queueDialog
        title: qsTr("File task queue")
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
                TaskPageButton {
                    hostWindow: root
                    id: queueNewer
                    label: qsTr("Newer")
                    symbol: "‹"
                    enabled: !queueDialog.view.loading && queueDialog.page > 0
                    onClicked: fileTasks.showQueuePage(queueDialog.page - 1)
                }
                Label { text: qsTr("Page %1 of %2").arg(queueDialog.page + 1).arg(queueDialog.view.pages) }
                TaskPageButton {
                    hostWindow: root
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
                        text: (modelData.retry_of ? qsTr("Retry · ") : "") + qsTr(modelData.operation_name)
                            + " · " + qsTr(modelData.state.replace(/_/g, " "))
                            + " · " + qsTr("%1 / %2 processed").arg(modelData.finished).arg(modelData.total)
                        textFormat: Text.PlainText
                        wrapMode: Text.WordWrap
                    }
                    GridLayout {
                        columns: root.compactWidth ? 2 : 4
                        Button { objectName: "details-batch-" + modelData.id; text: qsTr("Details"); onClicked: fileTasks.reviewBatch(modelData.id) }
                        Button {
                            objectName: "cancel-batch-" + modelData.id
                            text: modelData.cancel_requested ? qsTr("Cancelling…") : qsTr("Cancel batch")
                            visible: modelData.state === "queued" || modelData.state === "running"
                            enabled: !modelData.cancel_requested
                            onClicked: fileTasks.cancelBatch(modelData.id)
                        }
                        Button { objectName: "resume-batch-" + modelData.id; text: qsTr("Resume unstarted"); visible: modelData.can_resume; enabled: !fileTasks.busy; onClicked: fileTasks.resumeBatch(modelData.id) }
                        Button { objectName: "undo-batch-" + modelData.id; text: qsTr("Undo completed"); visible: modelData.can_undo_completed && fileTasks.undoingBatch !== modelData.id; enabled: !fileTasks.busy; onClicked: fileTasks.undoBatch(modelData.id) }
                        Button { objectName: "redo-batch-" + modelData.id; text: qsTr("Redo"); visible: fileTasks.redoBatchId === modelData.id; Accessible.name: fileTasks.redoLabel; onClicked: fileTasks.redoLatest() }
                        Button { text: qsTr("Stop undo"); visible: fileTasks.undoingBatch === modelData.id; onClicked: fileTasks.cancel() }
                    }
                    Label {
                        Layout.columnSpan: queueDialog.shortPanel ? 2 : 1
                        Layout.fillWidth: true
                        text: qsTr("Completed %1 · Skipped %2 · Failed %3 · Cancelled %4 · Undone %5 · Recovered %6 · Needs attention %7")
                            .arg(modelData.counts.completed || 0).arg(modelData.counts.skipped || 0)
                            .arg(modelData.counts.failed || 0).arg(modelData.counts.cancelled || 0)
                            .arg(modelData.counts.undone || 0).arg(modelData.counts.recovered || 0)
                            .arg(modelData.counts.needs_attention || 0)
                        textFormat: Text.PlainText
                        wrapMode: Text.WrapAnywhere
                    }
                    Label { Layout.columnSpan: queueDialog.shortPanel ? 2 : 1; Layout.fillWidth: true; visible: !!modelData.message; text: qsTr(modelData.message); textFormat: Text.PlainText; wrapMode: Text.WordWrap }
                }
            }
        }
    }
    // Keep the Trash browser and review dialogs out of ordinary window creation.
    property var trashPanel: null
    Component { id: trashFactory; FileTrashPanel { hostWindow: root } }
    function openTrash() {
        if (!trashPanel) trashPanel = trashFactory.createObject(root)
        trashPanel.dialog.open()
    }

    FileTaskDialog {
        hostWindow: root
        id: batchDetailsDialog
        title: qsTr("Batch item results")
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
                text: fileTasks.batchResultPending ? qsTr("Locating result…") : qsTr(fileTasks.batchResultError)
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
                TaskPageButton {
                    hostWindow: root
                    id: detailsFirst
                    label: qsTr("First")
                    symbol: "«"
                    enabled: detailsPrevious.enabled
                    onClicked: fileTasks.showBatchPage(0)
                }
                TaskPageButton {
                    hostWindow: root
                    id: detailsPrevious
                    label: qsTr("Previous")
                    symbol: "‹"
                    enabled: batchDetailsDialog.currentPage > 0 && !fileTasks.batchDetailsLoading
                    onClicked: fileTasks.showBatchPage(batchDetailsDialog.currentPage - 1)
                }
                Label {
                    id: detailsPageLabel
                    Layout.fillWidth: root.compactWidth
                    horizontalAlignment: Text.AlignHCenter
                    text: qsTr("Page %1 of %2").arg(batchDetailsDialog.currentPage + 1).arg(batchDetailsDialog.pageCount)
                }
                TaskPageButton {
                    hostWindow: root
                    id: detailsNext
                    label: qsTr("Next")
                    symbol: "›"
                    enabled: batchDetailsDialog.currentPage + 1 < batchDetailsDialog.pageCount && !fileTasks.batchDetailsLoading
                    onClicked: fileTasks.showBatchPage(batchDetailsDialog.currentPage + 1)
                }
                TaskPageButton {
                    hostWindow: root
                    id: detailsLast
                    label: qsTr("Last")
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
                        text: (modelData.position + 1) + " · " + qsTr(modelData.state.replace(/_/g, " "))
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
                        Button { text: qsTr("Undo"); visible: modelData.undo; enabled: !fileTasks.busy && !fileTasks.batchResultPending; onClicked: fileTasks.undo(modelData.id) }
                        Button { text: qsTr("Review recovery…"); visible: modelData.can_recover; enabled: !fileTasks.busy && !fileTasks.batchResultPending; onClicked: fileTasks.reviewRecovery(modelData.id) }
                        Button { objectName: "retry-item-" + modelData.id; text: qsTr("Retry"); visible: modelData.can_retry; enabled: !fileTasks.busy && !fileTasks.batchResultPending; onClicked: fileTasks.retryFailedItem(modelData.id) }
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
                    Label { Layout.fillWidth: true; visible: !!modelData.message; text: qsTr(modelData.message); textFormat: Text.PlainText; wrapMode: Text.WordWrap }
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
    Action { id: copyAction; text: qsTr("Copy…"); enabled: browser.selectedCount > 0; onTriggered: root.taskDialog("copy") }
    Action { id: moveAction; text: qsTr("Move…"); enabled: copyAction.enabled; onTriggered: root.taskDialog("move") }
    Action {
        id: renameAction
        text: browser.selectedCount > 1 ? qsTr("Batch Rename…") : qsTr("Rename…")
        enabled: browser.selectedCount > 0 && browser.canCreateFolder && !browser.busy
        onTriggered: {
            if (browser.selectedCount > 1) batchRenameDialog.showSelection()
            else root.taskDialog("rename")
        }
    }
    Action {
        id: trashAction
        text: qsTr("Move to Trash…")
        enabled: copyAction.enabled && browser.canCreateFolder && !browser.busy
        onTriggered: root.taskDialog("trash")
    }
    Action {
        id: browseTrashAction
        text: qsTr("Open Trash…")
        onTriggered: {
            if (actionsMenu.visible) {
                actionsMenu.openTrashOnClose = true
                actionsMenu.close()
            } else {
                Qt.callLater(root.openTrash)
            }
        }
    }
    // These commands act on the task history, independent of the rows
    // being refreshed after the preceding Undo or Redo.
    readonly property bool historyShortcutEnabled: active && listing.activeFocus && menuAvailable
        && (!browser.busy || browser.refreshing)
    Action {
        id: undoAction
        text: fileTasks.undoLabel || qsTr("Undo")
        enabled: fileTasks.canUndo
        onTriggered: fileTasks.undoLatest()
    }
    Shortcut {
        sequences: ["Ctrl+Z", "Meta+Z"]
        enabled: undoAction.enabled && root.historyShortcutEnabled
        autoRepeat: false
        onActivated: undoAction.trigger()
    }
    Action {
        id: redoAction
        text: fileTasks.redoLabel || qsTr("Redo")
        enabled: fileTasks.canRedo
        onTriggered: fileTasks.redoLatest()
    }
    Shortcut {
        sequences: ["Ctrl+Shift+Z", "Meta+Shift+Z"]
        enabled: redoAction.enabled && root.historyShortcutEnabled
        autoRepeat: false
        onActivated: redoAction.trigger()
    }
    Action { id: historyAction; text: qsTr("History"); onTriggered: { fileTasks.reloadHistory(); historyDialog.open(); } }
    Action {
        id: queueAction
        text: qsTr("Queue") + (fileTasks.queuedCount ? " (" + fileTasks.queuedCount + ")" : "")
        onTriggered: {
            fileTasks.reloadQueue()
            queueDialog.open()
        }
    }
    Action { id: newFolderAction; text: qsTr("New Folder…"); enabled: browser.canCreateFolder && !folderSearch.active; onTriggered: root.taskDialog("mkdir") }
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
        sequences: ["Alt+Return", "Alt+Enter", "Meta+I"]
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
    Action {
        id: moveHereAction
        text: qsTr("Move Here")
        enabled: pasteFilesAction.enabled
        onTriggered: fileTasks.moveFilesHere()
    }
    Shortcut {
        sequences: ["Ctrl+Alt+V", "Meta+Alt+V"]
        enabled: moveHereAction.enabled && root.listShortcutEnabled && root.menuAvailable
        autoRepeat: false
        onActivated: moveHereAction.trigger()
    }
    Action { id: newWindowAction; text: qsTr("New Window"); onTriggered: fileWindows.newWindow(browser) }
    // The native menu temporarily takes keyboard focus. Keep availability
    // tied to the owning window's dialogs and drags through that transition.
    readonly property bool menuAvailable: !chromeBlocked && !root.previewVisible && !folderSearch.active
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
        if (command === openWithAction) return "Ctrl+Alt+O"
        if (command === propertiesAction) return "Alt+Enter"
        if (command === undoAction) return "Ctrl+Z"
        if (command === redoAction) return "Ctrl+Shift+Z"
        if (command === cutFilesAction) return "Ctrl+X"
        if (command === copyFilesAction) return "Ctrl+C"
        if (command === pasteFilesAction) return "Ctrl+V"
        if (command === moveHereAction) return "Ctrl+Alt+V"
        if (command === duplicateAction) return "Ctrl+Shift+D"
        if (command === renameAction) return "Enter / F2"
        if (command === trashAction) return "Super+Backspace"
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
        required property string commandKey
        readonly property int placeIndex: browser.places.findIndex(item =>
            item.standard && item.available && item.label === placeName)
        available: placeIndex >= 0 && !browser.busy && !browser.addressPending
        onTriggered: if (enabled) {
            browser.place(placeIndex)
            root.returnFromPlaces()
        }
        property Shortcut binding: Shortcut {
            // Ctrl+Shift+D already duplicates files. Do not let the Desktop
            // shortcut compete with that action or the system's Super+D.
            sequences: destination.hint.startsWith("Ctrl+")
                ? [destination.hint, destination.commandKey] : [destination.commandKey]
            enabled: root.canChangeView && destination.enabled
            autoRepeat: false
            onActivated: destination.triggered()
        }
    }

    component ViewCommand: FileCommand {
        required property string mode
        readonly property bool chosen: fileWindows.viewMode === mode
        checkable: true
        Component.onCompleted: checked = chosen
        onChosenChanged: checked = chosen
        onTriggered: {
            root.changeView(mode, true)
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
            FileCommand { command: trashAction }
            Platform.MenuSeparator {}
            FileCommand { label: qsTr("Reopen Closed Tab"); hint: "Ctrl+Shift+T"; available: root.canReopenTab; onTriggered: root.reopenTab(false) }
            FileCommand { label: root.closeCommandLabel; hint: "Ctrl+W"; onTriggered: root.closeCurrentTab() }
        }
        Platform.Menu {
            id: exportedEditMenu
            onAboutToShow: chrome.presentedMenu = exportedEditMenu
            onAboutToHide: if (chrome.presentedMenu === exportedEditMenu) chrome.presentedMenu = null
            title: qsTr("Edit")
            FileCommand { command: undoAction }
            FileCommand { command: redoAction }
            Platform.MenuSeparator {}
            FileCommand { command: cutFilesAction }
            FileCommand { command: copyFilesAction }
            FileCommand { command: pasteFilesAction }
            FileCommand { command: moveHereAction }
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
            ViewCommand { label: qsTr("As Icons"); hint: "Ctrl+1"; mode: "icons" }
            ViewCommand { label: qsTr("As List"); hint: "Ctrl+2"; mode: "list" }
            ViewCommand { label: qsTr("As Columns"); hint: "Ctrl+3"; mode: "columns" }
            ViewCommand { label: qsTr("As Gallery"); hint: "Ctrl+4"; mode: "gallery" }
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
            PlaceCommand { placeName: "Home"; label: qsTr("Home"); hint: "Ctrl+Shift+H"; commandKey: "Meta+Shift+H" }
            PlaceCommand { placeName: "Desktop"; label: qsTr("Desktop"); hint: "Super+Shift+D"; commandKey: "Meta+Shift+D" }
            PlaceCommand { placeName: "Documents"; label: qsTr("Documents"); hint: "Ctrl+Shift+O"; commandKey: "Meta+Shift+O" }
            PlaceCommand { placeName: "Downloads"; label: qsTr("Downloads"); hint: "Ctrl+Alt+L"; commandKey: "Meta+Alt+L" }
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
            && !goPanel.visible && !fileMenu.visible && !listing.moving && !listingScroll.scrolling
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
            Accessible.ignored: true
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
    Luma.SidebarDrawer {
        id: placesDrawer
        reduceMotion: theme.reduceMotion
        width: Math.min(232, root.width - 24)
        height: root.height
        property bool resumeOnActivation: false
        function restoreBrowsing() {
            if (!root.active || visible) return
            const returning = resumeOnActivation
            resumeOnActivation = false
            // When the drawer closed while inactive, Qt may leave focus on
            // the window root. A click that focused any child takes priority.
            if (returning && root.activeFocusItem?.parent) return
            if (!actionsMenu.visible && !root.previewVisible && !root.chromeBlocked)
                root.focusFiles()
        }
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
            resumeOnActivation = false
            if (favoriteToggle.enabled) favoriteToggle.forceActiveFocus(Qt.TabFocusReason)
            else if (!places.focusLocation(0, 1)) places.forceActiveFocus(Qt.TabFocusReason)
        }
        onClosed: {
            if (favoriteOrderMenu.visible) favoriteOrderMenu.close()
            favoriteList.cancelReorder()
            if (root.finishPopupLocate(placesDrawer)) return
            Qt.callLater(placesDrawer.restoreBrowsing)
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
                    Keys.onPressed: event => Luma.TextCommands.handle(address, event)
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
                        chrome.pathOpen = false
                        root.focusFiles()
                    }
                    onSubmitted: {
                        chrome.pathOpen = false
                        // A resolved path can close the search as navigation completes.
                        Qt.callLater(root.focusFiles)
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
                        enabled: root.canSearch
                        hoverEnabled: true
                        text: root.nameFilterOpen ? (root.shortBrowser ? "×" : qsTr("Clear Filter"))
                                                  : (root.shortBrowser ? "⌕" : qsTr("Filter"))
                        Accessible.name: root.nameFilterOpen ? qsTr("Clear name filter") : qsTr("Filter folder names")
                        onClicked: root.nameFilterOpen ? root.closeNameFilter(true) : root.openNameFilter()
                    }
                }
                Item {
                    id: inlineTrail
                    // Isolate the trail from Search during resize. On scaled
                    // software outputs a cached layer can crop the glyphs.
                    layer.enabled: chrome.tabbedNavigation && visible && browser.renderScale === 1
                    clip: chrome.tabbedNavigation && !layer.enabled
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
                        if (browser.moveTabBefore(button.tabEntry.id, next ? next.tabEntry.id : 0)) {
                            // The model index changes before Row assigns its new x position.
                            tabRow.forceLayout()
                            reveal(button)
                        }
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
                                readonly property string numberKey: index >= 0 && index < 8 ? "Alt+" + (index + 1) : ""
                                readonly property bool lastTab: index === tabButtons.count - 1
                                Shortcut {
                                    sequences: (tabButton.numberKey ? [tabButton.numberKey] : [])
                                        .concat(tabButton.lastTab ? ["Alt+9"] : [])
                                    enabled: tabButtons.count > 1 && root.canChangeView && !tabContext.visible
                                        && !placesDrawer.visible && !actionsMenu.visible
                                    autoRepeat: false
                                    onActivated: {
                                        browser.switchTab(tabButton.index)
                                        root.focusFiles()
                                    }
                                }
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
                                readonly property int minimumTabWidth: chrome.unified && tabButtons.count === 2 ? 80 : 112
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
                                    const edge = event.key === Qt.Key_Home ? 0 : tabButtons.count - 1
                                    if (event.modifiers === (Qt.ControlModifier | Qt.ShiftModifier))
                                        tabs.moveFocused(tabButton, edge - index)
                                    else tabs.focusTab(edge)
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
                                    text: qsTr("Move")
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
                                    text: tabEntry.location + (tabButtons.count > 1
                                        ? (tabButton.numberKey ? " · " + tabButton.numberKey : tabButton.lastTab ? " · Alt+9" : "")
                                          + "\nDrag to reorder · Ctrl+Shift+←/→" : "")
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
                            if (inputMethodComposing) return Luma.TextCommands.handle(tabSearch, event)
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
                            default: return Luma.TextCommands.handle(tabSearch, event)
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
                    text: qsTr("Places")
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
                enabled: !folderSearch.active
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
                            Qt.callLater(root.openTrash)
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
                    CompactActionItem { objectName: "moveFilesHere"; command: moveHereAction; included: fileClipboard.available }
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
                    CompactActionItem { objectName: "redoTask"; included: root.compactWidth || redoAction.enabled; command: redoAction }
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
                        objectName: "filesColumnsView"
                        included: root.compactWidth && fileWindows.viewMode !== "columns"
                        enabled: included && root.canChangeView
                        text: qsTr("Show as Columns")
                        onTriggered: root.changeView("columns")
                    }
                    CompactMenuItem {
                        objectName: "filesGalleryView"
                        included: root.compactWidth && fileWindows.viewMode !== "gallery"
                        enabled: included && root.canChangeView
                        text: qsTr("Show as Gallery")
                        onTriggered: root.changeView("gallery")
                    }
                    CompactMenuItem {
                        objectName: "filesViewMode"
                        included: root.compactWidth
                        enabled: included && root.canChangeView
                        text: listing.listView ? qsTr("Show as Icons") : qsTr("Show as List")
                        onTriggered: root.changeView(listing.listView ? "icons" : "list")
                    }
                    CompactMenuItem {
                        objectName: "filesSmallerIcons"
                        included: root.compactWidth && fileWindows.iconView
                        enabled: included && root.canChangeView && fileWindows.iconSize > 0
                        text: qsTr("Smaller Icons")
                        onTriggered: root.changeIconSize(fileWindows.iconSize - 1)
                    }
                    CompactMenuItem {
                        objectName: "filesLargerIcons"
                        included: root.compactWidth && fileWindows.iconView
                        enabled: included && root.canChangeView && fileWindows.iconSize < 2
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
            ToolbarSymbol {
                glyph: "undo"
                id: undoTask
                visible: !root.compactWidth && undoAction.enabled
                action: undoAction
                hintText: text + " (" + root.commandHint(undoAction) + ")"
            }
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
                                        font.weight: openFavorite.highlighted ? Font.DemiBold : Font.Normal
                                        textFormat: Text.PlainText
                                        color: openFavorite.highlighted ? root.currentLocationText : theme.tokens.colors.text
                                        elide: Text.ElideMiddle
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
                                        text: qsTr("Move")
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
                            text: modelData.exchange === "Inbox" ? qsTr("Inbox")
                                : modelData.exchange === "Outbox" ? qsTr("Outbox")
                                : modelData.standard ? qsTr(modelData.label) : modelData.label
                            enabled: modelData.available
                            highlighted: browser.path === modelData.path && !favoriteList.showsCurrent
                            Accessible.description: modelData.exchange === "Inbox" ? qsTr("Uploads from the browser")
                                : modelData.exchange === "Outbox" ? qsTr("Downloads to the browser") : modelData.path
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
                                font.weight: placeRow.highlighted ? Font.DemiBold : Font.Normal
                                textFormat: Text.PlainText
                                color: !placeRow.enabled ? theme.tokens.colors.disabled
                                    : placeRow.highlighted ? root.currentLocationText : theme.tokens.colors.text
                                elide: Text.ElideMiddle
                            }
                            background: Rectangle {
                                radius: theme.highContrast ? theme.tokens.radius.medium : height / 2
                                color: placeRow.highlighted ? root.sidebarSelection
                                    : placeRow.hovered && !placesScroll.scrolling && !places.moving
                                        ? theme.tokens.colors.panel : theme.tokens.colors.transparent
                                border.width: placeRow.visualFocus || placeRow.dropMode.length > 0 ? 2 : 0
                                border.color: theme.tokens.colors.focus
                            }
                            Label {
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.rightMargin: 4
                                visible: placeRow.dropMode === "move"
                                text: qsTr("Move")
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
                    enabled: !folderSearch.active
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
                        visible: fileWindows.iconView && !root.compactWidth
                        enabled: visible && root.canChangeView
                        Accessible.name: qsTr("Icon size")
                        model: [qsTr("Small Icons"), qsTr("Medium Icons"), qsTr("Large Icons")]
                        currentIndex: fileWindows.iconSize
                        onActivated: index => root.changeIconSize(index)
                        onVisibleChanged: if (!visible && popup) popup.close()
                    }
                    ToolbarSymbol {
                        glyph: listing.listView ? "grid" : "list"
                        id: changeViewButton
                        visible: !root.compactWidth
                        enabled: root.canChangeView
                        text: listing.listView ? qsTr("Icons") : qsTr("List")
                        Accessible.name: listing.listView ? qsTr("Show as Icons") : qsTr("Show as List")
                        onClicked: root.changeView(listing.listView ? "icons" : "list")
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
                    component ScopeButton: ToolButton {
                        height: nameFilterInput.implicitHeight
                        leftPadding: 8
                        rightPadding: 8
                        background: Rectangle {
                            radius: theme.tokens.radius.medium
                            color: parent.checked ? theme.tokens.colors.selection
                                : parent.hovered ? theme.tokens.colors.panel : "transparent"
                            border.width: parent.activeFocus ? 2 : 0
                            border.color: theme.tokens.colors.focus
                        }
                        contentItem: Label {
                            text: parent.text
                            color: theme.tokens.colors.text
                            font.weight: parent.checked ? Font.DemiBold : Font.Normal
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                        }
                    }
                    Row {
                        id: searchScope
                        spacing: 4
                        visible: nameFilterSlot.width >= 242
                        ScopeButton {
                            visible: nameFilterSlot.width >= 420
                            checked: !folderSearch.active
                            text: qsTr("This Folder")
                            onClicked: root.searchSubfolders(false)
                        }
                        ScopeButton {
                            id: includeSubfolders
                            text: nameFilterSlot.width >= 420 ? qsTr("Include Subfolders") : qsTr("Subfolders")
                            checked: folderSearch.active
                            Accessible.description: qsTr("Toggle search scope with ⌘↩ or Ctrl+Enter")
                            onClicked: root.searchSubfolders(!folderSearch.active)
                        }
                    }
                    TextField {
                        id: nameFilterInput
                        parent: root.shortBrowser ? addressToolbar : nameFilterSlot
                        anchors.right: parent === nameFilterSlot ? parent.right : undefined
                        width: Math.min(304, parent.width - (parent === nameFilterSlot && searchScope.visible ? searchScope.width + 8 : 0))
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
                        placeholderText: folderSearch.active ? qsTr("Search subfolders by name") : qsTr("Filter folder names")
                        Accessible.name: placeholderText
                        maximumLength: 256
                        selectByMouse: true
                        text: browser.nameFilter
                        onTextEdited: browser.setNameFilter(text)
                        onAccepted: folderSearch.active ? searchResults.revealCurrent() : root.focusFiles()
                        Keys.onPressed: event => {
                            if (!inputMethodComposing && (event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
                                && (event.modifiers === Qt.ControlModifier || event.modifiers === Qt.MetaModifier)) {
                                if (!event.isAutoRepeat) root.searchSubfolders(!folderSearch.active)
                                event.accepted = true
                            } else if (!inputMethodComposing && event.key === Qt.Key_Down && folderSearch.active && !event.modifiers) {
                                searchResults.focusResults()
                                event.accepted = true
                            } else {
                                Luma.TextCommands.handle(nameFilterInput, event)
                            }
                        }
                        Keys.onEscapePressed: folderSearch.active ? root.searchSubfolders(false) : root.closeNameFilter(true)
                    }
                }
                Rectangle {
                    id: sortHeadings
                    Layout.fillWidth: true
                    implicitHeight: 28
                    visible: listing.detailedColumns && !folderSearch.active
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
                FileSearchResults {
                    id: searchResults
                    visible: folderSearch.active
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    listBase: listing.listBase
                    alternateRow: listing.alternateRow
                    onBackToFilter: root.searchSubfolders(false)
                    onEditRequested: nameFilterInput.forceActiveFocus(Qt.OtherFocusReason)
                }
                Item {
                    id: browsingArea
                    visible: !folderSearch.active
                    enabled: visible
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    readonly property int parentWidth: listing.columnsView && width >= 600
                        && !browser.atHome && browser.path !== "/" ? Math.min(248, Math.floor(width / 3)) : 0
                    readonly property int detailWidth: listing.columnsView && width >= 288
                        ? width - parentWidth - Math.min(288, Math.ceil((width - parentWidth) / 2)) : 0
                    readonly property int previewHeight: listing.gallery && listing.count
                        && height >= listing.rowHeight + 100 ? height - listing.rowHeight : 0
                    readonly property string demand: !visible || !root.visible || root.visibility === Window.Minimized
                        || root.showingTrash || root.previewVisible ? ""
                        : previewHeight ? "gallery" : parentWidth ? "columns-wide" : detailWidth ? "columns" : ""
                    readonly property bool showChild: !!detailWidth && !!browseViews.selection.directory
                        && !!browseViews.selection.readable
                    onDemandChanged: browseViews.configure(demand)
                    Component.onCompleted: browseViews.configure(demand)
                    Loader {
                        id: parentColumn
                        active: browsingArea.demand === "columns-wide"
                        width: Math.max(0, browsingArea.parentWidth - 1)
                        height: parent.height
                        sourceComponent: FileColumn {
                            ancestor: true
                            rowHeight: listing.rowHeight
                            selectionColor: root.passiveSelection
                            onNavigated: root.focusFiles()
                        }
                    }
                    Loader {
                        id: childColumn
                        active: !!browsingArea.demand && browsingArea.showChild
                        anchors.right: parent.right
                        width: Math.max(0, browsingArea.detailWidth - 1)
                        height: parent.height
                        sourceComponent: FileColumn {
                            ancestor: false
                            rowHeight: listing.rowHeight
                            selectionColor: root.passiveSelection
                            onNavigated: root.focusFiles()
                        }
                    }
                    Loader {
                        id: viewPreview
                        active: !!browsingArea.demand && !browsingArea.showChild
                        anchors.right: parent.right
                        width: listing.gallery ? parent.width : Math.max(0, browsingArea.detailWidth - 1)
                        height: listing.gallery ? browsingArea.previewHeight : parent.height
                        sourceComponent: FileSelectionPreview { sidebar: listing.columnsView }
                    }
                    Rectangle {
                        visible: browsingArea.parentWidth > 0
                        x: parentColumn.width
                        width: 1
                        height: parent.height
                        color: theme.tokens.colors.border
                    }
                    Rectangle {
                        visible: browsingArea.detailWidth > 0 || browsingArea.previewHeight > 0
                        x: listing.gallery ? 0 : parent.width - browsingArea.detailWidth
                        y: listing.gallery ? browsingArea.previewHeight - 1 : 0
                        width: listing.gallery ? parent.width : 1
                        height: listing.gallery ? 1 : parent.height
                        color: theme.tokens.colors.border
                    }
                }
                GridView {
                    id: listing
                    objectName: "files-list"
                    parent: browsingArea
                    anchors.fill: parent
                    anchors.leftMargin: browsingArea.parentWidth
                    anchors.rightMargin: browsingArea.detailWidth
                    anchors.topMargin: browsingArea.previewHeight
                    flow: gallery ? GridView.FlowTopToBottom : GridView.FlowLeftToRight
                    // Recycle the metadata controls as rows leave the viewport.
                    // Icon tiles keep their own thumbnail lifetime.
                    reuseItems: !iconView
                    // Keep text on whole rows of pixels during rebound so remote
                    // viewers can reuse the previous frame with CopyRect.
                    pixelAligned: true
                    Luma.PixelScroll {
                        id: listingScroll
                        stretchLimit: 10
                        view: listing
                        enabled: listing.interactive && !listing.gallery && bottom > listing.originY
                        reduceMotion: theme.reduceMotion
                    }
                    WheelHandler {
                        target: null
                        enabled: listing.gallery && listing.interactive && listing.contentWidth > listing.width
                        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                        onWheel: event => {
                            if (event.pixelDelta.x || event.angleDelta.x) {
                                event.accepted = false
                                return
                            }
                            const delta = event.pixelDelta.y || event.angleDelta.y / 120 * listing.cellWidth
                            const left = listing.originX - listing.leftMargin
                            listing.cancelFlick()
                            listing.contentX = Math.max(left, Math.min(left + listing.contentWidth - listing.width,
                                                                    listing.contentX - delta))
                            event.accepted = true
                        }
                    }
                    clip: true
                    focus: true
                    activeFocusOnTab: true
                    model: browser
                    currentIndex: browser.selectedRow
                    keyNavigationEnabled: false
                    function renameAnchor() {
                        if (root.compactWidth || !currentItem?.entrySelected || currentItem.pooled || moving) return null
                        const label = currentItem.nameLabel
                        const point = label.mapToItem(listing, 0, 0)
                        if (point.y < 0 || point.y + label.height > height) return null
                        const span = iconView ? cellWidth - 2 : label.width + 8
                        if (span < 90) return null
                        const left = iconView ? point.x + (label.width - span) / 2 : point.x - 4
                        const anchor = mapToItem(root.contentItem, Math.max(0, Math.min(width - span, left)),
                                                 point.y + label.height / 2)
                        return { generation: browser.generation, row: browser.selectedRow, scroll: contentY,
                                 width: root.width, height: root.height,
                                 left: Math.round(anchor.x), center: anchor.y, span: span, labelHeight: label.height }
                    }
                    // A second click on the selected name may still be the first half
                    // of a double-click. Defer editing until that gesture has expired.
                    Timer {
                        id: nameClick
                        interval: Qt.styleHints.mouseDoubleClickInterval
                        property string revision
                        property int generation
                        onTriggered: {
                            if (generation === browser.generation && revision === browser.selectionRevision
                                    && root.listShortcutEnabled && root.menuAvailable && renameAction.enabled
                                    && browser.selectedCount === 1 && listing.renameAnchor())
                                renameAction.trigger()
                        }
                    }
                    onContentYChanged: nameClick.stop()
                    Keys.onShortcutOverride: event => {
                        nameClick.stop()
                        backgroundTap.invalidate()
                        event.accepted = false
                    }
                    readonly property string viewMode: fileWindows.viewMode
                    readonly property bool listView: viewMode === "list"
                    readonly property bool columnsView: viewMode === "columns"
                    readonly property bool gallery: viewMode === "gallery"
                    readonly property bool iconView: viewMode === "icons" || gallery
                    readonly property bool detailedColumns: listView && root.width >= 760 && !root.compactHeight
                    readonly property bool bandedRows: listView && !theme.highContrast
                    readonly property bool roundedRows: !iconView && (detailedColumns || !theme.highContrast)
                    readonly property int columnPadding: 8
                    readonly property int columnGap: columnsView ? 8 : 10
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
                    readonly property int listIconWidth: root.shortBrowser || columnsView || detailedColumns ? 18 : 25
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
                    readonly property int iconSize: gallery ? 1 : fileWindows.iconSize
                    readonly property var iconMetrics: [
                        { columnWidth: 94, iconWidth: 34, rowHeight: 78, shortIconWidth: 24, shortRowHeight: 56 },
                        { columnWidth: 112, iconWidth: 44, rowHeight: 96, shortIconWidth: 30, shortRowHeight: 68 },
                        { columnWidth: 148, iconWidth: 62, rowHeight: 126, shortIconWidth: 40, shortRowHeight: 92 }
                    ][iconSize]
                    readonly property int iconWidth: root.shortBrowser ? iconMetrics.shortIconWidth : iconMetrics.iconWidth
                    readonly property int tileGutter: iconView ? 8 : 0
                    readonly property int columnCount: fileWindows.iconView
                        ? Math.max(1, Math.floor(width / iconMetrics.columnWidth)) : 1
                    readonly property int rowHeight: columnsView ? (theme.highContrast ? 34 : 28) : iconView
                        ? (root.shortBrowser ? iconMetrics.shortRowHeight : iconMetrics.rowHeight) : (root.shortBrowser ? 30 : detailedColumns ? (theme.highContrast ? 34 : 26) : 48)
                    cellWidth: gallery ? iconMetrics.columnWidth
                        : iconView ? Math.max(1, Math.floor(width / columnCount)) : Math.max(1, width)
                    cellHeight: gallery ? Math.max(1, height) : rowHeight
                    // Split the trailing gutter and the remainder of integer cell widths.
                    leftMargin: gallery ? Math.max(4, Math.floor((width - count * cellWidth + tileGutter) / 2))
                        : iconView ? Math.floor((width - columnCount * cellWidth + tileGutter) / 2) : 0
                    rightMargin: -leftMargin
                    readonly property bool thumbnailsEnabled: visible && iconView && root.visible && root.visibility !== Window.Minimized
                    readonly property int firstVisibleIndex: gallery ? Math.max(0, Math.floor((contentX - originX) / cellWidth))
                        : Math.max(0, Math.floor((contentY - originY) / rowHeight)) * columnCount
                    readonly property int endVisibleIndex: gallery ? Math.min(count, Math.ceil((contentX - originX + width) / cellWidth))
                        : Math.min(count, Math.ceil((contentY - originY + height) / rowHeight) * columnCount)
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
                            if (!fileWindows.iconView || listing.iconSizeAnchor) return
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
                    onViewModeChanged: {
                        backgroundTap.invalidate()
                        if (browser.diagnostics) uiDiagnostics.layoutPending = true
                        cancelFlick()
                        nameClick.stop()
                        marquee.cancel()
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
                        if (gallery) {
                            nameJump.clear()
                            navigateRows(direction, event.modifiers)
                            event.accepted = true
                            return
                        }
                        if (columnsView && event.modifiers === Qt.NoModifier && !browser.busy) {
                            nameJump.clear()
                            if (direction < 0) browser.up()
                            else if (browser.selectedCount === 1 && currentItem?.entrySelected
                                     && currentItem.entryInfo.directory) browser.activate(currentIndex)
                            event.accepted = true
                            return
                        }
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
                    // Preserve a visible current item through reflow without undoing a manual scroll.
                    function keepCurrentVisible(previousExtent, reflow = false) {
                        if (!currentItem || moving) return
                        const offset = gallery ? contentX : contentY
                        const start = gallery ? currentItem.x : currentItem.y
                        const end = start + (gallery ? currentItem.width : currentItem.height)
                        if (start < offset || end > offset + previousExtent) return
                        if (!reflow && end <= offset + (gallery ? width : height)) return
                        const index = currentIndex
                        const generation = browser.generation
                        Qt.callLater(function() {
                            if (currentIndex === index && browser.generation === generation
                                    && (gallery ? contentX : contentY) === offset && !moving)
                                revealCurrent()
                        })
                    }
                    property real previousViewportHeight: 0
                    property real previousViewportWidth: 0
                    onHeightChanged: {
                        backgroundTap.invalidate()
                        const before = previousViewportHeight
                        previousViewportHeight = height
                        if (!gallery && height < before) keepCurrentVisible(before)
                    }
                    onWidthChanged: {
                        backgroundTap.invalidate()
                        const before = previousViewportWidth
                        previousViewportWidth = width
                        if (gallery && width < before) keepCurrentVisible(before)
                    }
                    // Detailed and compact lists can exchange row heights without a smaller viewport.
                    onCellHeightChanged: if (listView) keepCurrentVisible(height, true)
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
                    property Item dragPointer: null
                    Drag.onDragFinished: {
                        const pointer = dragPointer
                        dragPointer = null
                        Drag.active = false
                        fileTasks.endFileDrag()
                        // A delayed platform drag can finish without delivering
                        // a mouse release to the original row.
                        if (pointer && pointer.pressed && pointer.dragAttempted)
                            browser.releaseFileDragGrab(pointer)
                    }
                    function startFileDrag(moving, pointer) {
                        const payload = fileTasks.beginFileDrag(fileDragSource, moving)
                        if (!payload["text/uri-list"]) return
                        dragPointer = pointer
                        Drag.mimeData = payload
                        Drag.active = true
                    }
                    Item { id: fileDragSource }
                    FileDropArea {
                        id: fileDrop
                        parent: listing
                        anchors.fill: parent
                        // A stationary pointer sends no position change when the folder
                        // watcher reloads the grid. Recheck only the original binding.
                        readonly property bool recheckPending: containsDrag && !!boundRow && mode.length > 0
                            && generation !== browser.generation && !browser.busy
                        onRecheckPendingChanged: if (recheckPending) Qt.callLater(recheckFolder)
                        function recheckFolder() {
                            if (!recheckPending) return
                            listing.forceLayout()
                            const index = rowAt(fileDrop.drag)
                            if (index === boundRow.index && fileTasks.fileDropTargetCurrent(fileDrop, "row", index))
                                generation = browser.generation
                            else
                                clearTarget()
                        }
                        readonly property int folderRow: {
                            const item = listing.itemAtIndex(row)
                            return item && item.entryInfo.directory ? row : -1
                        }
                        isSourceRow: function(drag, index) {
                            return drag.source === fileDragSource && browser.rowSelected(index)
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
                            text: qsTr("Move")
                            color: theme.tokens.colors.text
                            background: Rectangle { color: theme.tokens.colors.surface }
                        }
                    }
                    ScrollBar.vertical: ScrollBar { id: gridScrollBar; z: 4; visible: !listing.gallery }
                    ScrollBar.horizontal: ScrollBar { id: galleryScrollBar; z: 4; visible: listing.gallery }
                    // Map Command only for selection. Drag and keyboard shortcuts still see the raw modifiers.
                    function pointerSelectionModifiers(modifiers) {
                        return modifiers & Qt.MetaModifier ? modifiers | Qt.ControlModifier : modifiers
                    }
                    FileGridMarquee {
                        id: marquee
                        parent: listing
                        anchors.fill: parent
                        z: 2
                        enabled: fileWindows.iconView && root.active && !browser.busy && !root.chromeBlocked
                            && !root.previewVisible && !listing.Drag.active && !fileDrop.containsDrag
                        view: listing
                        scrollBar: gridScrollBar
                        columns: listing.columnCount
                        gutter: listing.tileGutter
                        generation: browser.generation
                        selectionRevision: browser.selectionRevision
                        selectionModifiers: listing.pointerSelectionModifiers
                        dragDistance: fileTasks.dragDistance
                        accent: theme.tokens.colors.focus
                        onBackgroundPressed: {
                            nameClick.stop()
                            listing.keyboardAction = null
                            fileOpener.cancelDefault()
                            nameJump.clear()
                            listing.forceActiveFocus(Qt.MouseFocusReason)
                        }
                        onBackgroundClicked: browser.clearSelection()
                        onCommitted: (generation, revision, indices, lead, modifiers) =>
                            browser.selectGridRegion(generation, revision, indices, lead, modifiers)
                    }
                    TapHandler {
                        id: backgroundTap
                        parent: listing
                        acceptedButtons: Qt.LeftButton
                        acceptedModifiers: Qt.NoModifier
                        function invalidate() { pressGeneration = -1 }
                        property int pressGeneration: -1
                        property string pressRevision
                        onPressedChanged: if (pressed) {
                            nameClick.stop()
                            pressGeneration = browser.generation
                            pressRevision = browser.selectionRevision
                        }
                        onTapped: point => {
                            // The icon grid commits clicks and drag selections together on release.
                            if (fileWindows.iconView || browser.busy || pressGeneration !== browser.generation
                                    || pressRevision !== browser.selectionRevision) return
                            const bar = listing.gallery ? galleryScrollBar : gridScrollBar
                            if (bar.size < 1 && bar.contains(bar.mapFromItem(null, point.scenePosition))) return
                            const p = listing.contentItem.mapFromItem(null, point.scenePosition)
                            const item = listing.itemAtIndex(listing.indexAt(p.x, p.y))
                            if (item && item.contains(item.mapFromItem(null, point.scenePosition))) return
                            listing.forceActiveFocus(Qt.MouseFocusReason)
                            browser.clearSelection()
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
                    function commandModifier(event) {
                        return event.modifiers === Qt.ControlModifier || event.modifiers === Qt.MetaModifier
                    }
                    // Commit on a matching release. A held Enter must not submit a
                    // dialog it just opened, or leak in from another text field.
                    property var keyboardAction: null
                    function beginKeyboardAction(event, rename) {
                        if (event.isAutoRepeat || !root.listShortcutEnabled || !root.menuAvailable) return
                        const row = browser.selectionTarget()
                        if (row < 0 || (rename && !renameAction.enabled)) return
                        keyboardAction = {
                            key: event.key, generation: browser.generation, row: row, rename: rename,
                            revision: browser.selectionRevision,
                            handle: rename ? "" : fileOpener.beginDefault(row, fileOpener.inputReceipt())
                        }
                    }
                    function verticalKey(event, direction) {
                        nameJump.clear()
                        event.accepted = true
                        if (!commandModifier(event)) listing.moveVertically(direction, event.modifiers)
                        else if (direction > 0) beginKeyboardAction(event, false)
                        else if (!event.isAutoRepeat && root.listShortcutEnabled && root.menuAvailable) browser.up()
                    }
                    Keys.onDownPressed: event => verticalKey(event, 1)
                    Keys.onUpPressed: event => verticalKey(event, -1)
                    Keys.onLeftPressed: event => listing.moveHorizontally(-1, event)
                    Keys.onRightPressed: event => listing.moveHorizontally(1, event)
                    Keys.onPressed: event => {
                        if (event.key === Qt.Key_Menu || (event.key === Qt.Key_F10 && event.modifiers === Qt.ShiftModifier)) {
                            if (!event.isAutoRepeat) {
                                const index = browser.selectionTarget()
                                const view = index < 0 ? null : listing.itemAtIndex(index)
                                const point = view ? view.mapToItem(listing, Math.min(28, view.width / 2), view.height / 2)
                                                   : Qt.point(16, 16)
                                fileMenu.openAt(index, Qt.point(point.x, Math.max(0, Math.min(point.y, listing.height))))
                            }
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                            event.accepted = true
                            if (!(event.modifiers & ~Qt.KeypadModifier)) beginKeyboardAction(event, true)
                        }
                        else if (event.key === Qt.Key_O && commandModifier(event)) {
                            event.accepted = true
                            beginKeyboardAction(event, false)
                        }
                        else if ((event.key === Qt.Key_J || event.key === Qt.Key_K) && event.modifiers === Qt.ControlModifier) {
                            event.accepted = true
                            listing.moveVertically(event.key === Qt.Key_J ? 1 : -1, Qt.ControlModifier)
                        }
                        else if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                            listing.navigateRows(event.key === Qt.Key_Home ? -count : count, event.modifiers)
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown) {
                            const rowsPerPage = gallery ? Math.max(1, Math.floor(width / cellWidth))
                                : Math.max(1, Math.floor(height / rowHeight)) * columnCount
                            listing.navigateRows(event.key === Qt.Key_PageUp ? -rowsPerPage : rowsPerPage,
                                                 event.modifiers)
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_A && commandModifier(event)) { browser.selectAll(); event.accepted = true; }
                        else if (event.matches(StandardKey.Copy) || (event.key === Qt.Key_C && event.modifiers === Qt.MetaModifier)) {
                            if (!event.isAutoRepeat) fileTasks.copyFiles()
                            event.accepted = true
                        }
                        else if (event.matches(StandardKey.Cut)) {
                            if (!event.isAutoRepeat) fileTasks.cutFiles()
                            event.accepted = true
                        }
                        else if (event.matches(StandardKey.Paste) || (event.key === Qt.Key_V && event.modifiers === Qt.MetaModifier)) {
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
                    onActiveFocusChanged: {
                        if (!activeFocus) {
                            nameClick.stop()
                            backgroundTap.invalidate()
                            marquee.cancel()
                        }
                        if (!activeFocus && keyboardAction) {
                            keyboardAction = null
                            fileOpener.cancelDefault()
                        }
                    }
                    Keys.onReleased: event => {
                        const press = keyboardAction
                        if (!press || press.key !== event.key) return
                        event.accepted = true
                        if (event.isAutoRepeat) return
                        keyboardAction = null
                        if (!root.listShortcutEnabled || !root.menuAvailable || press.generation !== browser.generation
                                || press.revision !== browser.selectionRevision || press.row !== browser.selectionTarget()) {
                            fileOpener.cancelDefault()
                            return
                        }
                        if (press.rename) renameAction.trigger()
                        else if (press.handle.length) fileOpener.finishDefault(press.handle, fileOpener.inputReceipt())
                        else fileOpener.activateFolder(press.row)
                    }
                    onCurrentIndexChanged: if (currentIndex >= 0) positionViewAtIndex(currentIndex, GridView.Contain)
                    delegate: ItemDelegate {
                        id: row
                        required property int index
                        required property var entryInfo
                        required property bool entrySelected
                        property bool pooled: false
                        objectName: pooled ? "" : "file-row-" + index
                        // Ignoring removes this child from its parent. A reader holding the
                        // old AT-SPI object must also observe that it is no longer showing.
                        visible: !pooled
                        Accessible.ignored: pooled
                        GridView.onPooled: {
                            pooled = true
                            selectionEventsReady = false
                            selectionEvents.retire(row)
                            if (detailCells.includes(detailHint.target?.parent)) detailHint.target = null
                            if (detailCells.includes(detailHint.dismissedCell)) detailHint.dismissedCell = null
                            rowPointer.awaitingRefresh = false
                            rowPointer.sourceKey = ""
                            rowPointer.activationHandle = ""
                            rowPointer.doubleActivation = false
                            rowPointer.dragAttempted = true
                        }
                        GridView.onReused: {
                            pooled = false
                            selectionEventsReady = true
                        }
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
                        Binding on topPadding { when: listing.detailedColumns || listing.columnsView || row.twoLineCaption; value: listing.iconView ? 4 : 1 }
                        Binding on bottomPadding { when: listing.detailedColumns || listing.columnsView || row.twoLineCaption; value: listing.iconView ? 2 : 1 }
                        // Keep the icon and size aligned when metadata folds below the name.
                        Binding on leftPadding { when: !listing.iconView; value: listing.columnPadding }
                        Binding on rightPadding { when: !listing.iconView; value: listing.columnPadding }
                        highlighted: marquee.preview(index, entrySelected)
                        Accessible.role: Accessible.ListItem
                        Accessible.selectable: true
                        Accessible.selected: entrySelected
                        Accessible.onSelectedChanged: if (selectionEventsReady && root.active)
                            selectionEvents.queue(row, entrySelected)
                        Accessible.name: entryInfo.name + ", " + kind + ", " + entryInfo.size_label + (!entryInfo.readable ? qsTr(", not accessible") : (entryInfo.read_only ? qsTr(", read-only") : ""))
                        Accessible.description: (moveTarget ? qsTr("Move here. ") : "") + qsTr("Modified %1").arg(entryInfo.modified_label)
                        Accessible.onPressAction: if (!pooled && root.active && !root.chromeBlocked && !root.previewVisible) selectRow()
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
                            id: rowPointer
                            property string activationHandle: ""
                            property bool doubleActivation: false
                            property bool preserveSelection: false
                            property bool dragAttempted: false
                            onPressedChanged: if (listing.dragPointer === rowPointer) listing.dragPointer = null
                            property string sourceKey: ""
                            property bool awaitingRefresh: false
                            property bool pendingMove: false
                            property bool pressedDuringRefresh: false
                            readonly property bool resumeReady: awaitingRefresh && !browser.busy
                            onResumeReadyChanged: if (resumeReady) Qt.callLater(resumeDrag)
                            function resumeDrag() {
                                if (!resumeReady) return
                                awaitingRefresh = false
                                if (pressed && root.active && sourceKey && sourceKey === browser.dragSourceKey(index)
                                        && (!pendingMove || fileTasks.moveModifierHeld()))
                                    listing.startFileDrag(pendingMove, rowPointer)
                            }
                            property point pressPoint
                            property int pressGeneration
                            property int pressModifiers
                            property bool namePressed: false
                            function overName(mouse) {
                                const point = fileName.mapFromItem(rowPointer, mouse.x, mouse.y)
                                const width = Math.min(fileName.width, fileName.contentWidth)
                                const left = listing.iconView ? (fileName.width - width) / 2 : 0
                                return point.y >= 0 && point.y < fileName.height
                                    && point.x >= left && point.x < left + width
                            }
                            onPressed: mouse => {
                                detailHint.dismiss()
                                nameJump.clear()
                                pressPoint = Qt.point(mouse.x, mouse.y)
                                pressGeneration = browser.generation
                                pressedDuringRefresh = browser.busy
                                pressModifiers = mouse.modifiers
                                dragAttempted = false
                                awaitingRefresh = false
                                preserveSelection = mouse.modifiers === Qt.NoModifier && row.entrySelected
                                namePressed = preserveSelection && browser.selectedCount === 1
                                    && root.listShortcutEnabled && overName(mouse)
                                // A Shift click selects a range on release. A Shift drag
                                // starts with just the pressed row or the existing selection.
                                if (!preserveSelection && mouse.modifiers !== Qt.ShiftModifier)
                                    browser.pick(index, listing.pointerSelectionModifiers(mouse.modifiers))
                                listing.forceActiveFocus()
                                sourceKey = mouse.modifiers === Qt.NoModifier || mouse.modifiers === Qt.ShiftModifier
                                    ? browser.dragSourceKey(index) : ""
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
                                    // Reuse a Shift drag only for the original selection, with
                                    // the same modifier at press, threshold and resumption.
                                    if (!sourceKey || pressModifiers !== mouse.modifiers) return
                                    pendingMove = moving
                                    awaitingRefresh = true
                                    return
                                }
                                if (!row.entrySelected) browser.pick(index, Qt.NoModifier)
                                listing.startFileDrag(moving, rowPointer)
                            }
                            onClicked: mouse => { listing.forceActiveFocus(); }
                            onDoubleClicked: mouse => { nameClick.stop(); doubleActivation = true; mouse.accepted = false; }
                            onReleased: mouse => {
                                awaitingRefresh = false
                                const original = activationHandle; activationHandle = ""
                                if (!dragAttempted && (preserveSelection || pressModifiers === Qt.ShiftModifier) && containsMouse
                                        && pressGeneration === browser.generation)
                                    browser.pick(index, pressModifiers)
                                if (!dragAttempted && doubleActivation && containsMouse && row.entrySelected
                                        && pressGeneration === browser.generation) {
                                    if (original.length) fileOpener.finishDefault(original,fileOpener.inputReceipt())
                                    else fileOpener.activateFolder(index)
                                } else {
                                    fileOpener.cancelDefault()
                                    if (namePressed && !dragAttempted && containsMouse && mouse.modifiers === Qt.NoModifier
                                            && pressGeneration === browser.generation && overName(mouse)) {
                                        nameClick.revision = browser.selectionRevision
                                        nameClick.generation = pressGeneration
                                        nameClick.restart()
                                    }
                                }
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
                                : row.hovered && !listingScroll.scrolling && !listing.moving ? theme.tokens.colors.sidebar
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
                                                                        : (root.shortBrowser ? 20 : listing.detailedColumns || listing.columnsView ? 22 : 29)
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
                                Loader {
                                    active: row.entryInfo.link
                                    anchors.left: parent.left
                                    anchors.bottom: parent.bottom
                                    transformOrigin: Item.BottomLeft
                                    scale: Math.max(11, Math.min(22, Math.round(entryArtwork.width * 0.42))) / 18
                                    sourceComponent: Shapes.Shape {
                                        width: 18
                                        height: 18
                                        Accessible.ignored: true
                                        Shapes.ShapePath {
                                            // Outline the mark itself instead of covering the icon with a box.
                                            strokeColor: theme.tokens.colors.surface
                                            strokeWidth: 1.5
                                            joinStyle: Shapes.ShapePath.RoundJoin
                                            fillColor: theme.tokens.colors.text
                                            PathSvg {
                                                path: row.entryInfo.unavailable
                                                    ? "M7 2 H12 L11 11 H8 Z M8 13 H11 V16 H8 Z"
                                                    : "M2 16 Q1 7 9 5 L7 2 L16 2 L13 11 L11 8 Q5 9 2 16 Z"
                                            }
                                        }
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
                                    readonly property bool abbreviated: truncated ||
                                        (wrappedName !== "" && wrappedName !== row.entryInfo.name &&
                                         wrappedName.replace("\n", "") !== row.entryInfo.name)
                                    DetailHover {
                                        label: row.entryInfo.name
                                        enabled: fileName.abbreviated
                                    }
                                    Layout.fillWidth: true
                                    text: wrappedName || row.entryInfo.name
                                    textFormat: Text.PlainText
                                    font: row.font
                                    readonly property string wrappedName: {
                                        if (!row.twoLineCaption) return ""
                                        const name = row.entryInfo.name
                                        const limit = row.availableWidth
                                        const extent = rowMetrics.advanceWidth(name)
                                        if (extent <= limit)
                                            return ""
                                        return browser.wrappedIconCaption(name, font, limit)
                                    }
                                    wrapMode: wrappedName ? Text.Wrap : Text.NoWrap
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
                                Layout.row: 0
                                Layout.column: 2
                                visible: listing.columnsView && row.entryInfo.directory && !row.moveTarget
                                text: "›"
                                font.pixelSize: 18
                                color: row.metadataInk
                                Accessible.ignored: true
                            }
                            Text {
                                id: fileType
                                DetailHover {}
                                parent: listing.detailedColumns ? rowColumns : fileNameStack
                                Layout.row: listing.detailedColumns ? 0 : 1
                                Layout.column: listing.detailedColumns ? 2 : 0
                                Layout.fillWidth: !listing.detailedColumns
                                Layout.preferredWidth: listing.detailedColumns ? listing.kindColumnWidth : -1
                                visible: !root.shortBrowser && listing.listView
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
                                visible: listing.listView && root.width >= 760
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
                                text: qsTr("Move")
                                font: row.font
                                color: row.accented && !listing.iconView ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                                Accessible.ignored: true
                            }
                            Text {
                                id: fileSize
                                Layout.row: 0
                                Layout.column: 4
                                visible: listing.listView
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
                        Luma.ActionButton {
                            id: searchBelow
                            appearance: theme
                            primary: true
                            horizontalPadding: 14
                            verticalPadding: 6
                            anchors.horizontalCenter: parent.horizontalCenter
                            visible: browser.nameFilter.trim().length > 0 && !browser.busy
                                && listing.height >= (emptyFolderArt.visible ? 158 : 72)
                            text: qsTr("Search Subfolders")
                            onClicked: root.searchSubfolders(true)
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
                                    // The software renderer can repaint a changed Shape outside
                                    // its Flickable's clip when the palette changes.
                                    visible: crumbButton.crumbEntry.depth > 0
                                        && crumbButton.x + x + width > breadcrumbs.contentX
                                        && crumbButton.x + x < breadcrumbs.contentX + breadcrumbs.width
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
                                    text: qsTr("Move")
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
                    text: !folderSearch.active && !listing.iconView && !browser.addressPending && !browser.busy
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
                text: fileTasks.showProgress ? (qsTr(fileTasks.message) || fileTasks.progress)
                    : (fileTasks.taskAnnouncement || (root.compactWidth ? qsTr(fileOpener.message) : "") || root.browsingStatus)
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
                text: qsTr(fileOpener.message)
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.text
            }
            ProgressBar {
                id: taskProgress
                readonly property bool animate: indeterminate && !theme.reduceMotion && !fileTasks.conflict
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
                        x: taskProgress.indeterminate ? (parent.width - width) * (taskProgress.animate ? phase : 0.5)
                            : taskProgress.mirrored ? parent.width - width : 0
                        SequentialAnimation on phase {
                            running: taskProgress.visible && taskProgress.animate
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
                text: qsTr("Cancel")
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
    // Resizing, switching views and inserting Undo move toolbar targets. Publish the new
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
        property real lastOffset: 0
        property int skippedScrollSnapshots: 0
        onTriggered: {
            // Performance runs only need the listing position after it settles.
            if (browser.settledScrollDiagnostics && listing.contentY !== lastOffset) {
                lastOffset = listing.contentY
                ++skippedScrollSnapshots
                return
            }
            if (!layoutPending && !conflictDialog.visible) publish()
        }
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
                    rows.push({index: item.index, name: item.entryInfo.name, textFormat: item.nameLabel.textFormat,
                        typeLabel: item.typeLabel.visible ? item.typeLabel.text : "",
                        nameLines: item.nameLabel.lineCount, nameBox: item.nameLabel.abbreviated ? box(item.nameLabel) : null,
                        typeTruncated: item.typeLabel.truncated, nameTruncated: item.nameLabel.abbreviated,
                        modifiedLabel: item.detailCells[2].text, modifiedTruncated: item.detailCells[2].truncated,
                        detailCells: sortHeadings.visible ? item.detailCells.map(cell => box(cell)) : [],
                        geometry: box(item), dropTarget: item.dropTarget, thumbnail: thumbnailBox});
                }
            }
            let favoriteRows = [];
            for (let item of favoriteList.contentItem.children) {
                if (item.visible && item.objectName && item.objectName.indexOf("favorite-row-") === 0)
                    favoriteRows.push({path: item.favoriteEntry.path, label: item.openButton.text, symbol: item.symbol,
                                       labelTruncated: item.openButton.contentItem.truncated,
                                       emphasized: item.openButton.contentItem.font.weight === Font.DemiBold,
                                       open: box(item.openButton), handle: box(item.dragHandle),
                                       remove: box(item.removeButton), mode: item.dropMode});
            }
            for (let row of places.contentItem.children) {
                const item = row.button
                if (item?.visible && item.objectName.indexOf("place-row-") === 0)
                    locations.push({index: item.index, path: item.modelData.path, mode: item.dropMode,
                                    emphasized: item.contentItem.font.weight === Font.DemiBold,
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
                        // Unlaid menu rows can share the first row's coordinates.
                        const list = actionsMenu.contentItem
                        const center = item.mapToItem(list.contentItem, item.width / 2, item.height / 2)
                        compactActions.push({name: item.objectName, index: index, geometry: geometry,
                            inView: geometry.y >= viewport.y && geometry.y + geometry.height <= viewport.y + viewport.height
                                && list.indexAt(center.x, center.y) === index})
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
            skippedScrollSnapshots: uiDiagnostics.skippedScrollSnapshots,
            folderTitleIcon: chrome.headerTabs && tabButtons.count === 1,
            singleToolbar: chrome.packed, locationButton: locationButton.visible ? box(locationButton) : ({}),
            addressLabel: address.abbreviate ? browser.locationLabel : address.text,
            addressPending: browser.addressPending, addressError: browser.addressError,
            addressVisible: address.visible, nameFilterOpen: root.nameFilterOpen, nameFilterText: browser.nameFilter,
            nameFilterInput: nameFilterInput.visible ? box(nameFilterInput) : ({}), nameFilterButton: box(nameFilterButton),
            includeSubfolders: includeSubfolders.visible ? box(includeSubfolders) : ({}),
            searchBelow: searchBelow.visible ? box(searchBelow) : ({}),
            subfolderSearch: folderSearch.active ? {
                state: folderSearch.state, status: searchResults.status, current: searchResults.view.currentIndex,
                results: folderSearch.rows.map(row => ({name: row.name, detail: row.detail, folder: row.folder})),
                reveal: box(searchResults.showButton), viewport: box(searchResults.view)
            } : null,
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
            listingStatusDetail: listingStatus.visible ? listingStatus.Accessible.description : "",
            viewWarning: fileWindows.viewWarning,
            viewMode: listing.viewMode, iconView: fileWindows.iconView, iconSize: listing.iconSize, columns: listing.columnCount,
            viewWorkers: browseViews.diagnostics(),
            parentColumn: parentColumn.active ? Object.assign(box(parentColumn), { count: parentColumn.item?.count ?? 0,
                index: browseViews.parentIndex }) : {},
            childColumn: childColumn.active ? Object.assign(box(childColumn), { count: childColumn.item?.count ?? 0,
                ready: !!browseViews.childColumn && !browseViews.childColumn.busy && !browseViews.childColumn.error }) : {},
            viewPreview: viewPreview.active ? Object.assign(box(viewPreview), { status: selectionPreview.status,
                kind: selectionPreview.kind, image: !!viewPreview.item?.imageReady, text: !!viewPreview.item?.hasText }) : {},
            stripX: listing.gallery ? listing.contentX - listing.originX : 0,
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
                first: box(moveTabFirst), last: box(moveTabLast),
                firstEnabled: moveTabFirst.enabled, lastEnabled: moveTabLast.enabled,
                moveExisting: moveExistingTab.visible ? box(moveExistingTab) : ({}), moveWindow: box(moveTabWindow)},
            tabMoveTargets: {opened: tabMoveTargets.opened, target: tabMoveTargets.target,
                entries: tabMoveTargets.destinations.map((item, index) => ({
                    slot: item.slot, path: item.path, geometry: box(tabMoveTargets.itemAt(index))
                }))},
            tabMenuMoving: tabMenu.opened && tabMenu.contentItem.moving,
            tabMenuViewport: tabMenu.opened ? box(tabMenu.contentItem) : ({}), tabChoices: tabChoices,
            fileDragActive: listing.Drag.active, fileDropActive: fileDrop.showingTarget,
            fileDragRow: fileDrop.containsDrag ? fileDrop.rowAt(fileDrop.drag) : -1,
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
            operationVisible: operationDialog.visible, operationOpening: operationOpening, operationKind: operationDialog.operation,
            inlineRename: operationDialog.visible && operationDialog.inlineRename,
            operationAccept: box(operationDialog.inlineRename ? renameSubmit : operationDialog.standardButton(Dialog.Ok)),
            destination: box(destination), destinationText: destination.text,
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
            operationCancel: operationDialog.visible && !operationDialog.inlineRename ? box(operationDialog.standardButton(Dialog.Cancel)) : ({}),
            operationHeading: operationDialog.shortPanel ? operationDialog.shortHeading : operationDialog.title,
            destinationSelection: destination.selectedText,
            conflictVisible: conflictDialog.visible, keepBoth: box(keepBoth), replaceTask: box(replaceTask), skipTask: box(skipTask), cancelConflict: box(cancelConflict),
            mergeTask: mergeTask.visible ? box(mergeTask) : null,
            conflictOpened: conflictDialog.opened,
            conflictFrame: conflictDialog.visible ? box(conflictDialog.background) : ({}),
            conflictViewport: conflictDialog.visible ? box(conflictScroll) : ({}),
            conflictScrollOffset: conflictDialog.visible ? conflictScroll.contentY - conflictScroll.originY : 0,
            conflictItemId: conflictDialog.opened ? fileTasks.conflictItemId : "",
            conflictApplyRemaining: applyRemaining.visible ? box(applyRemaining) : null,
            conflictApplyRemainingChecked: applyRemaining.checked,
            visibleRows: rows, visiblePlaces: locations, crumbs: crumbs}
            browser.recordUi(Object.assign(snapshot, root.trashPanel
                ? root.trashPanel.diagnostics(box)
                : {trashVisible: false, trashRows: [], trashLoading: false, trashDeleteVisible: false,
                   trashRestoreToVisible: false, trashSelectedCount: 0, emptyTrashCount: 0},
                root.previewPanel
                ? root.previewPanel.diagnostics(box, rotatedBox)
                : {previewVisible: false, previewOpened: false}))
        }
    }
}
