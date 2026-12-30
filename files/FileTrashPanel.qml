import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

Item {
    id: panel
    required property var hostWindow
    readonly property alias dialog: trashBrowser

    function diagnostics(box) {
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
        return {
            trashVisible: trashBrowser.visible,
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
            trashClose: trashBrowser.visible ? box(trashBrowser.standardButton(Dialog.Close)) : ({})
        }
    }

    component TrashActionButton: Button {
        id: trashAction
        background: TrashButtonFace {}
        DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
        Binding on implicitWidth {
            when: panel.hostWindow.compactWidth
            value: Math.max(56, trashAction.implicitContentWidth + trashAction.leftPadding + trashAction.rightPadding)
        }
    }
    component TrashCaption: Label {
        property string glyph: ""
        text: panel.hostWindow.compactWidth && glyph ? "" : parent.text
        color: parent.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        Accessible.ignored: true
        ToolbarGlyph {
            visible: panel.hostWindow.compactWidth && !!parent.glyph
            anchors.centerIn: parent
            scale: 0.85
            symbol: parent.glyph
            ink: parent.color
            cutout: theme.tokens.colors.surface
        }
    }
    component TrashButtonFace: Rectangle {
        implicitWidth: panel.hostWindow.height < 180 ? 0 : panel.hostWindow.compactWidth ? 32 : 72
        implicitHeight: panel.hostWindow.height < 180 ? 22 : 28
        radius: height / 2
        color: !parent.enabled ? "transparent" : parent.down ? theme.tokens.colors.selection
            : parent.hovered ? theme.tokens.colors.sidebar : theme.tokens.colors.surface
        border.width: parent.visualFocus ? 2 : 1
        border.color: parent.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
    }
    FileTaskDialog {
        hostWindow: panel.hostWindow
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
        title: qsTranslate("Files", "Trash")
        focus: true
        standardButtons: Dialog.Close
        readonly property var view: fileTasks.trashView
        readonly property var selection: fileTasks.trashSelection
        readonly property int page: view.page || 0
        readonly property int pages: view.pages || 1
        readonly property bool stackedActions: (shortPanel || panel.hostWindow.shortBrowser) && width < 460
        readonly property bool inlineActions: (shortPanel || panel.hostWindow.shortBrowser) && !stackedActions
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
            if (!panel.hostWindow.reviewEmptyTrashOnOpen || !panel.hostWindow.active || !opened || view.loading) return
            panel.hostWindow.reviewEmptyTrashOnOpen = false
            if (view.total > 0 && !view.error) {
                pendingFocusRow = -1
                fileTasks.prepareEmptyTrash()
            }
        }
        onViewChanged: {
            if (view.loading) return
            if (pendingFocusRow >= 0 || nameFilter !== loadedFilter) Qt.callLater(updateFilterAndFocus)
            if (panel.hostWindow.reviewEmptyTrashOnOpen) Qt.callLater(prepareStartupReview)
        }
        Timer {
            id: trashFilterDelay
            interval: 200
            onTriggered: trashBrowser.updateFilterAndFocus()
        }
        Shortcut {
            sequences: ["Ctrl+F", "Meta+F"]
            enabled: trashBrowser.opened && !trashRestoreTo.visible && !trashDelete.visible
            autoRepeat: false
            onActivated: trashBrowser.openFilter()
        }
        // Only the focused list or its selected-items action can put
        // anything back. A dialog, a text field or stale rows cannot.
        Shortcut {
            sequence: "Meta+Backspace"
            autoRepeat: false
            enabled: trashBrowser.opened && panel.hostWindow.active && !trashBrowser.waiting
                && !trashRestoreTo.visible && !trashDelete.visible
                && (trashContents.view.currentItem?.rowFocused === true || trashRestoreSelected.activeFocus)
            onActivated: {
                if (trashBrowser.selection.count > 0) {
                    if (trashRestoreSelected.enabled) trashRestoreSelected.clicked()
                    return
                }
                const row = trashContents.view.currentItem
                if (row?.rowFocused && row.modelData.can_restore)
                    panel.hostWindow.restoreTrashItem(row.modelData.id)
            }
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
            panel.hostWindow.reviewEmptyTrashOnOpen = false
            pendingFocusRow = -1
            trashFilterDelay.stop()
            filterOpen = false
            trashNameFilter.clear()
            fileTasks.dismissTrash()
            Qt.callLater(() => {
                if (panel.hostWindow.active && !panel.hostWindow.chromeBlocked) panel.hostWindow.focusFiles()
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
                text: panel.hostWindow.compactWidth ? qsTranslate("Files", "Put Back") : qsTranslate("Files", "Put Back Selected")
                Accessible.name: qsTranslate("Files", "Put Back Selected")
                ToolTip.visible: hovered || visualFocus
                ToolTip.text: qsTranslate("Files", "Put Back (⌘⌫)")
                visible: trashBrowser.selection.count > 0
                enabled: !trashBrowser.waiting && trashBrowser.selection.original
                onClicked: {
                    if (!fileTasks.restoreSelectedTrash()) return
                    trashBrowser.close()
                    Qt.callLater(panel.hostWindow.focusFiles)
                }
            }
            TrashActionButton {
                id: trashRestoreSelectedTo
                objectName: "trash-restore-selected-to"
                text: panel.hostWindow.compactWidth ? qsTranslate("Files", "Restore To…") : qsTranslate("Files", "Restore Selected To…")
                Accessible.name: qsTranslate("Files", "Restore selected items to a folder")
                visible: trashBrowser.selection.count > 0
                enabled: !trashBrowser.waiting && trashBrowser.selection.alternate
                onClicked: {
                    if (!fileTasks.prepareRestoreTrashSelectionTo()) return
                    trashRestoreTo.itemName = qsTranslate("Files", "%1 selected").arg(trashBrowser.selection.count)
                    trashRestoreFolder.text = fileTasks.restoreTrashFolder()
                    trashRestoreTo.open()
                }
            }
            TrashActionButton {
                id: trashDeleteSelected
                objectName: "trash-delete-selected"
                text: panel.hostWindow.compactWidth ? qsTranslate("Files", "Delete…") : qsTranslate("Files", "Delete Selected…")
                Accessible.name: qsTranslate("Files", "Delete all selected items from Trash")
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
                TaskPageButton {
                    hostWindow: panel.hostWindow
                    id: trashPrevious
                    visible: trashBrowser.showPages
                    contentItem: TrashCaption { glyph: "back" }
                    background: TrashButtonFace {}
                    label: qsTranslate("Files", "Previous")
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
                    readonly property string pageText: qsTranslate("Files", "%1 of %2").arg(trashBrowser.page + 1).arg(trashBrowser.pages)
                    text: trashBrowser.selection.count
                        ? qsTranslate("Files", "%1 · %2 selected").arg(pageText).arg(trashBrowser.selection.count) : pageText
                    Accessible.name: pageText
                }
                TaskPageButton {
                    hostWindow: panel.hostWindow
                    id: trashNext
                    visible: trashBrowser.showPages
                    contentItem: TrashCaption { glyph: "forward" }
                    background: TrashButtonFace {}
                    label: qsTranslate("Files", "Next")
                    symbol: "›"
                    enabled: !trashBrowser.waiting && trashBrowser.page + 1 < trashBrowser.pages
                    onClicked: trashBrowser.requestPage(trashBrowser.page + 1, 0)
                }
                Button {
                    id: trashRefresh
                    contentItem: TrashCaption { glyph: "refresh" }
                    background: TrashButtonFace {}
                    objectName: "trash-refresh"
                    text: panel.hostWindow.compactWidth ? "↻" : qsTranslate("Files", "Refresh")
                    Accessible.name: qsTranslate("Files", "Refresh Trash")
                    Layout.preferredWidth: trashBrowser.shortPanel ? 30 : implicitWidth
                    enabled: !trashBrowser.waiting
                    onClicked: trashBrowser.requestPage(trashBrowser.page, Math.max(0, trashContents.view.currentIndex))
                }
                Button {
                    id: trashFilterButton
                    contentItem: TrashCaption { glyph: trashBrowser.filterOpen ? "closeTab" : "search" }
                    background: TrashButtonFace {}
                    objectName: "trash-filter-button"
                    text: trashBrowser.filterOpen ? (panel.hostWindow.compactWidth ? "×" : qsTranslate("Files", "Clear Filter"))
                                                  : (panel.hostWindow.compactWidth ? "⌕" : qsTranslate("Files", "Filter"))
                    Accessible.name: trashBrowser.filterOpen ? qsTranslate("Files", "Clear Trash filter") : qsTranslate("Files", "Filter Trash by name")
                    Layout.preferredWidth: trashBrowser.shortPanel ? 30 : implicitWidth
                    onClicked: trashBrowser.filterOpen ? trashBrowser.clearFilter() : trashBrowser.openFilter()
                }
                Button {
                    id: emptyTrash
                    contentItem: TrashCaption {}
                    leftPadding: trashBrowser.shortPanel ? 4 : 10
                    rightPadding: leftPadding
                    background: TrashButtonFace {}
                    text: panel.hostWindow.compactWidth ? qsTranslate("Files", "Empty…") : qsTranslate("Files", "Empty Trash…")
                    Accessible.name: qsTranslate("Files", "Empty Trash")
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
                    Keys.onPressed: event => Luma.TextCommands.handle(trashNameFilter, event)
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    placeholderText: qsTranslate("Files", "Filter Trash by name")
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
                    text: qsTranslate("Files", "%1 matches").arg(trashBrowser.view.total)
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
                text: trashBrowser.waiting ? qsTranslate("Files", "Checking Trash…")
                    : trashBrowser.view.error || (trashBrowser.nameFilter.length ? qsTranslate("Files", "No matching names") : qsTranslate("Files", "Trash is empty"))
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
                accessibleLabel: qsTranslate("Files", "Items in Trash")
                focusPolicy: Qt.NoFocus
                readingContext: trashBrowser.visible ? "trash:" + trashBrowser.page + ":" + trashBrowser.loadedFilter : ""
                model: fileTasks.trashItems
                Item {
                    id: trashSelectionNotice
                    anchors.fill: parent
                    readonly property bool available: panel.hostWindow.active && trashBrowser.opened
                        && !trashRestoreTo.visible && !trashDelete.visible
                    property int count: -1
                    property bool legacy: false
                    visible: legacy && available && count === trashBrowser.selection.count
                    Accessible.role: Accessible.Notification
                    Accessible.name: qsTranslate("Files", "%1 selected").arg(count)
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
                            Accessible.name: qsTranslate("Files", "Select %1").arg(modelData.name)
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
                            Accessible.description: !trashSelect.enabled && !trashBrowser.waiting ? qsTranslate("Files", "Selection limit reached") : ""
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
                        text: modelData.location || qsTranslate("Files", "Original location unavailable")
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
                        text: qsTranslate("Files", "Deleted %1").arg(modelData.deleted.replace("T", " "))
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
                            text: qsTranslate("Files", "Put Back")
                            ToolTip.visible: hovered || visualFocus
                            ToolTip.text: qsTranslate("Files", "Put Back (⌘⌫)")
                            focusPolicy: trashRow.current ? Qt.StrongFocus : Qt.ClickFocus
                            Accessible.description: modelData.location
                            visible: modelData.can_restore
                            enabled: !trashBrowser.waiting
                            onClicked: panel.hostWindow.restoreTrashItem(modelData.id)
                        }
                        Button {
                            id: trashRestoreAlternate
                            background: TrashButtonFace {}
                            objectName: "restore-trash-to-" + modelData.id
                            text: qsTranslate("Files", "Restore To…")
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
                            text: panel.hostWindow.compactWidth ? qsTranslate("Files", "Delete…") : qsTranslate("Files", "Delete Permanently…")
                            focusPolicy: trashRow.current ? Qt.StrongFocus : Qt.ClickFocus
                            Accessible.name: qsTranslate("Files", "Delete permanently")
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
        hostWindow: panel.hostWindow
        id: trashRestoreTo
        property string itemName
        property bool browseError: false
        readonly property bool browsing: fileTasks.trashRestoreBrowsing
        readonly property bool validFolder: fileTasks.validRestoreTrashFolder(trashRestoreFolder.text)
        title: qsTranslate("Files", "Restore To")
        shortHeading: qsTranslate("Files", "Restore %1 to folder").arg(itemName)
        regularWidth: Math.min(500, panel.hostWindow.contentItem.width - 24)
        regularHeight: Math.min(180, panel.hostWindow.contentItem.height - 16)
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: {
            browseError = false
            const button = standardButton(Dialog.Ok)
            button.text = qsTranslate("Files", "Restore")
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
            Qt.callLater(panel.hostWindow.focusFiles)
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
                    placeholderText: qsTranslate("Files", "Absolute folder path")
                    Accessible.name: qsTranslate("Files", "Destination folder")
                    readOnly: trashRestoreTo.browsing
                    selectByMouse: true
                    onAccepted: if (trashRestoreTo.validFolder && !trashRestoreTo.browsing) trashRestoreTo.accept()
                }
                Button {
                    id: trashRestoreBrowse
                    text: qsTranslate("Files", "Browse…")
                    Accessible.name: qsTranslate("Files", "Browse for a destination folder")
                    enabled: !trashRestoreTo.browsing
                    onClicked: trashRestoreTo.browseError = !fileWindows.browseRestoreFolder(browser, trashRestoreFolder.text)
                }
            }
            Label {
                Layout.fillWidth: true
                visible: trashRestoreTo.browseError
                text: qsTranslate("Files", "The folder chooser could not open. Enter the destination path.")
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
        hostWindow: panel.hostWindow
        id: trashDelete
        property string itemId
        property string itemName
        property int emptyCount: 0
        property int selectedCount: 0
        title: emptyCount > 0 ? qsTranslate("Files", "Empty Trash")
            : selectedCount > 0 ? qsTranslate("Files", "Delete Selection") : qsTranslate("Files", "Delete Permanently")
        shortHeading: emptyCount > 0 || selectedCount > 0 ? title : itemName
        readonly property bool roomy: emptyCount > 0 && panel.hostWindow.contentItem.width >= 360 && panel.hostWindow.contentItem.height >= 268
        regularWidth: roomy ? 324 : Math.min(440, panel.hostWindow.contentItem.width - 24)
        regularHeight: roomy ? 236 : Math.min(174, panel.hostWindow.contentItem.height - 16)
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
                text: qsTranslate("Files", "Cancel")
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
                text: trashDelete.emptyCount > 0 ? qsTranslate("Files", "Empty Trash") : qsTranslate("Files", "Delete")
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
                Qt.callLater(panel.hostWindow.focusFiles)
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
                    ? qsTranslate("Files", "Permanently delete 1 item from Trash?")
                    : trashDelete.selectedCount === 1 ? qsTranslate("Files", "Permanently delete the selected item?")
                    : trashDelete.selectedCount > 1
                    ? qsTranslate("Files", "Permanently delete all %1 selected items?").arg(trashDelete.selectedCount)
                    : trashDelete.emptyCount > 1
                        ? qsTranslate("Files", "Permanently delete %1 items from Trash?").arg(trashDelete.emptyCount)
                        : qsTranslate("Files", "This will permanently delete the item from Trash."))
                    + (trashDelete.roomy ? "\n" + qsTranslate("Files", "This action can’t be undone.") : "")
                wrapMode: Text.WordWrap
            }
        }
    }
}
