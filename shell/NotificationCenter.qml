import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import "../ui/Luma" as Luma

Popup {
    id: center
    readonly property var headerLabels: [centerTitle.text, quietHour.text, quietButton.text, emptyState.text]
    required property var bridge
    required property var controller
    property var clockSource: null
    readonly property bool explicitPosition: true
    required property point parentPosition
    required property int bottomLimit
    readonly property var nativeMenuWindow: centerContent.Window.window
    readonly property int recentCount: history.count
    property bool historyMounted: false
    property int foldAnimations: 0
    property bool initialFocusPending: false
    property bool previousQuiet: controller.doNotDisturb
    property string quietAnnouncement: ""
    property var historyFocus: null
    property bool searchOpen: false
    property var searchOrigin: null
    property bool clearingSearch: false
    NotificationTime { id: historyClock; running: center.opened }
    signal diagnosticsChanged()
    onSearchOpenChanged: diagnosticsChanged()
    popupType: Popup.Window
    focus: true
    readonly property int widthLimit: Math.min(420, bridge.outputWidth - 24)
    width: widthLimit
    property int monthOffset: 0
    readonly property var month: clockSource && visible ? desktopCalendar.panelMonth(clockSource.instant, monthOffset) : null
    readonly property int monthHeader: 32
    function calendarKey(event) {
        if (!monthOpen || event.modifiers) return false
        if (event.key === Qt.Key_Left) monthOffset--
        else if (event.key === Qt.Key_Right) monthOffset++
        else if (event.key === Qt.Key_Home) monthOffset = 0
        else return false
        return true
    }
    readonly property real popupHeightBudget: Math.min(bridge.outputHeight - 48,
        bottomLimit - parentPosition.y - theme.tokens.space.sm)
    // Reserve room for six weeks before exposing navigation. A longer month
    // must not hide the controls that let the user get back.
    readonly property int monthPitch: Math.min(30, Math.floor((popupHeightBudget - 204 - monthHeader) / 5))
    readonly property int monthExtra: month ? monthHeader + (month.weeks - 1) * monthPitch : 0
    readonly property bool canExpand: month !== null && controller.centerAvailable && !controller.hasNotices
        && !controller.hasHistory && !searchOpen && controller.quietUntilMs <= 0
        && monthPitch >= 24
    property bool monthOpen: false
    onMonthOpenChanged: if (!monthOpen) monthOffset = 0
    onCanExpandChanged: if (!canExpand) monthOpen = false
    // Keep the full history viewport while filtering existing notices. Opening
    // search in an empty inbox needs just one more row.
    readonly property int preferredHeight: controller.hasNotices ? 500
        : 204 + (searchOpen ? 32 + theme.tokens.space.sm : monthOpen ? monthExtra : 0)
    readonly property real heightLimit: Math.max(1, Math.min(preferredHeight, popupHeightBudget))
    height: heightLimit
    readonly property bool scrollHeader: heightLimit < 180
    padding: theme.tokens.space.lg
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    Component.onCompleted: bridge.registerPopup(center)
    onParentPositionChanged: if (opened) Qt.callLater(reposition)
    onWidthLimitChanged: Qt.callLater(reposition)
    onHeightLimitChanged: Qt.callLater(reposition)
    onHeightChanged: Qt.callLater(fitHeight)

    function fitHeight() {
        // A newer native configure can arrive while the popup item still has
        // the previous height. Align the painting and hit testing to that window.
        if (!opened || nativeMenuWindow?.height !== heightLimit) return
        const frame = contentItem.parent
        if (frame && frame === background.parent && frame.height !== heightLimit)
            frame.height = heightLimit
    }
    function reposition() {
        if (!opened) return
        fitHeight()
        bridge.repositionPopup(center, widthLimit, heightLimit)
    }
    function openPair(press, release) {
        if (bridge.beginPopupInput(center, 0, press, release)) open()
    }
    function openKey() {
        if (bridge.beginPopupInput(center, 1, bridge.capturePopupInput(), "")) open()
    }
    function openAccessible() {
        if (bridge.beginPopupAccessible(center)) open()
    }
    function prepareNativePopup() {
        if (!opened || !bridge.windowMenuFocused(center)) return
        if (initialFocusPending) {
            initialFocusPending = false
            if (quietButton.enabled) quietButton.forceActiveFocus(Qt.TabFocusReason)
            else centerContent.forceActiveFocus()
        }
        if (historyMounted) return
        // Building the history delegates must not delay the native popup grab.
        historyMounted = true
        if (scroll.contentItem) scroll.contentItem.contentY = scroll.contentItem.originY
    }
    function publishQuietChange() {
        if (!opened || !bridge.windowMenuFocused(center)) return
        quietAnnouncement = previousQuiet ? qsTr("Do Not Disturb is on") : qsTr("Do Not Disturb is off")
        quietStatus.visible = true
    }
    Connections {
        target: center.bridge
        function onNativeFocusChanged() { Qt.callLater(center.prepareNativePopup) }
    }
    Connections {
        target: center.nativeMenuWindow
        function onXChanged() { Qt.callLater(center.reposition) }
        function onWidthChanged() { Qt.callLater(center.reposition) }
        function onHeightChanged() { Qt.callLater(center.reposition) }
    }
    Connections {
        target: center.controller
        function onHistoryChanging() {
            if (!center.clearingSearch) center.historyFocus = center.captureHistoryFocus()
        }
        function onHistoryChanged() {
            if (!center.clearingSearch) center.restoreHistoryFocus()
        }
        function onCenterChanged() {
            if (center.previousQuiet === center.controller.doNotDisturb) return
            center.previousQuiet = center.controller.doNotDisturb
            if (!center.opened) return
            quietStatus.visible = false
            Qt.callLater(center.publishQuietChange)
        }
    }
    onOpened: {
        Qt.callLater(reposition)
        previousQuiet = controller.doNotDisturb
        initialFocusPending = true
        // Let the native window activation settle before publishing child focus.
        Qt.callLater(prepareNativePopup)
        diagnosticsChanged()
    }
    onClosed: {
        monthOpen = false
        quietStatus.visible = false
        initialFocusPending = false
        historyFocus = null
        searchOrigin = null
        historyMounted = false
        searchOpen = false
        searchField.text = ""
        // Drop the previous control's scoped focus before reopening the native window.
        centerContent.forceActiveFocus(Qt.OtherFocusReason)
        diagnosticsChanged()
    }

    function openSearch() {
        if (!opened || !controller.centerAvailable || !bridge.windowMenuFocused(center)) return
        if (!searchOpen && !searchOrigin) searchOrigin = captureBrowsePosition()
        searchOpen = true
        searchField.forceActiveFocus(Qt.ShortcutFocusReason)
        searchField.selectAll()
        if (scrollHeader) Qt.callLater(reveal, searchField)
    }

    function closeSearch() {
        const original = searchOrigin
        const opening = bridge.windowMenuOpening(center)
        clearingSearch = true
        searchField.text = ""
        searchOpen = false
        clearingSearch = false
        // The unfiltered delegates and the larger header lay out after the
        // query changes. Restore only in the popup that started the search.
        Qt.callLater(function() {
            if (searchOpen || searchOrigin !== original || !opened || !bridge.windowMenuFocused(center)
                    || bridge.windowMenuOpening(center) !== opening) return
            searchOrigin = null
            restoreBrowsePosition(original)
        })
    }

    function captureBrowsePosition() {
        const flick = scroll.contentItem
        const top = flick.contentY
        const origin = {offset: Math.max(0, top - flick.originY), row: null,
                        focus: captureHistoryFocus(), focusOffset: null}
        if (origin.focus) {
            const item = nativeMenuWindow.activeFocusItem
            const y = item.mapToItem(flick.contentItem, 0, 0).y
            if (y >= top && y + item.height <= top + flick.height) origin.focusOffset = y - top
        }
        if (top <= flick.originY + 1 || (scrollHeader && top < scrollingHeader.height)) return origin
        for (let index = 0; index < history.count; ++index) {
            const row = history.itemAt(index)
            if (!row) continue
            const y = row.mapToItem(flick.contentItem, 0, 0).y
            if (y + row.height > top) {
                origin.row = {id: row.notificationInfo.id, index,
                              group: row.collapsed ? row.notificationInfo.application : "", offset: y - top}
                break
            }
        }
        return origin
    }

    function restoreBrowsePosition(origin) {
        if (!origin) return
        const flick = scroll.contentItem
        let top = flick.originY + origin.offset
        let row = null
        if (origin.row) {
            const anchor = origin.row
            row = findHistoryRow(anchor.id, anchor.group)
                || historyNeighbor(anchor.index)
            if (row) top = row.mapToItem(flick.contentItem, 0, 0).y - anchor.offset
        }
        const focus = origin.focus
        const focusRow = focus ? findHistoryRow(focus.id, focus.part.application || "") : null
        const target = focus ? historyFocusTarget(focus, focusRow)
            : row && scrollHeader ? row.focusTarget({operation: "summary"})
            : quietButton.enabled ? quietButton : centerContent
        // An arrival can move a group header to another row. When the original
        // control survives, keep its screen position through that layout change.
        if (focusRow && origin.focusOffset !== null && focusRow.focusPart(target)?.operation === focus.part.operation)
            top = target.mapToItem(flick.contentItem, 0, 0).y - origin.focusOffset
        setScrollTop(top)
        target.forceActiveFocus(Qt.ShortcutFocusReason)
        if (target !== centerContent && (target !== quietButton || scrollHeader)) Qt.callLater(reveal, target)
    }

    function searchShortcut(event) {
        if (event.key === Qt.Key_F && (event.modifiers === Qt.ControlModifier || event.modifiers === Qt.MetaModifier)) {
            openSearch()
            return true
        }
        if (event.key === Qt.Key_Escape && searchOpen) {
            closeSearch()
            return true
        }
        return false
    }

    function focusHistoryRow(index) {
        const summary = history.itemAt(index)?.focusTarget({operation: "summary"})
        if (summary) {
            summary.forceActiveFocus(Qt.TabFocusReason)
            reveal(summary)
        }
    }

    function pageThroughBody(row, direction) {
        const flick = scroll.contentItem
        const top = row.mapToItem(flick.contentItem, 0, 0).y
        const bottom = top + row.height - flick.height
        const before = flick.contentY
        const limit = direction < 0 ? Math.max(flick.originY, top)
            : Math.min(bottom, flick.originY + flick.contentHeight - flick.height)
        if ((limit - before) * direction < 1) return false
        const page = Math.max(1, flick.height - theme.tokens.space.lg)
        flick.cancelFlick()
        flick.contentY = before + direction * Math.min(page, Math.abs(limit - before))
        return true
    }

    function reveal(item) {
        if (!opened || !item.activeFocus) return
        const flick = scroll.contentItem
        const position = item.mapToItem(flick.contentItem, 0, 0)
        const margin = theme.tokens.space.xs
        let top = flick.contentY
        if (position.y < top + margin) top = position.y - margin
        else if (position.y + item.height > top + flick.height - margin)
            top = position.y + item.height + margin - flick.height
        setScrollTop(top)
    }

    function setScrollTop(top) {
        const flick = scroll.contentItem
        flick.cancelFlick()
        flick.contentY = Math.max(flick.originY, Math.min(top,
            flick.originY + Math.max(0, flick.contentHeight - flick.height)))
    }

    function revealFocusedHistory() {
        if (!opened || !bridge.windowMenuFocused(center)) return
        const item = nativeMenuWindow?.activeFocusItem
        const content = scroll.contentItem?.contentItem
        if (!content || !item) return
        let ancestor = item
        while (ancestor && ancestor !== content) ancestor = ancestor.parent
        if (ancestor) reveal(item)
    }

    function headerFocusTarget() {
        // An empty search still accepts input. On short outputs its editor
        // also replaces the entire Do Not Disturb row.
        if (!controller.centerAvailable) return centerContent
        return searchOpen ? searchField : quietButton
    }

    function restoreFocus() {
        if (initialFocusPending || !opened || !bridge.windowMenuFocused(center)
                || !quietButton.enabled || !nativeMenuWindow) return
        const item = nativeMenuWindow.activeFocusItem
        if (!item || item === centerContent || item === scroll.contentItem) headerFocusTarget().forceActiveFocus()
    }

    function captureHistoryFocus() {
        if (!opened || !historyMounted || !bridge.windowMenuFocused(center) || !nativeMenuWindow) return null
        const item = nativeMenuWindow.activeFocusItem
        if (!item) return null
        for (let index = 0; index < history.count; ++index) {
            const row = history.itemAt(index)
            const part = row ? row.focusPart(item) : null
            if (part) return {id: row.notificationInfo.id, index, part}
        }
        return null
    }

    function findHistoryRow(id, group = "") {
        for (let index = 0; index < history.count; ++index) {
            const row = history.itemAt(index)
            if (!row) continue
            if (group ? row.notificationInfo.heading && row.notificationInfo.application === group
                      : row.notificationInfo.id === id) return row
        }
        return null
    }

    function historyNeighbor(index) {
        return history.count ? history.itemAt(Math.min(index, history.count - 1)) : null
    }

    function historyFocusTarget(anchor, row = findHistoryRow(anchor.id, anchor.part.application || "")) {
        if (row) return row.focusTarget(anchor.part)
        const neighbor = historyNeighbor(anchor.index)
        if (neighbor) return neighbor.focusTarget({operation: "summary"})
        return headerFocusTarget()
    }

    function restoreHistoryFocus() {
        const anchor = historyFocus
        historyFocus = null
        if (!anchor || !opened || !bridge.windowMenuFocused(center)) return
        const target = historyFocusTarget(anchor)
        if (!target.activeFocus) target.forceActiveFocus(Qt.TabFocusReason)
        Qt.callLater(center.revealFocusedHistory)
    }

    function navigateHistory(event) {
        const key = event.key
        const step = key === Qt.Key_Up || key === Qt.Key_Down
        if (!step && key !== Qt.Key_Home && key !== Qt.Key_End
                && key !== Qt.Key_PageUp && key !== Qt.Key_PageDown) return false
        if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return false
        if (!history.count || !opened || !bridge.windowMenuFocused(center)) return false
        let target = 0
        if (key === Qt.Key_End) target = history.count - 1
        else if (step || key === Qt.Key_PageUp || key === Qt.Key_PageDown) {
            const direction = key === Qt.Key_Up || key === Qt.Key_PageUp ? -1 : 1
            const anchor = captureHistoryFocus()
            if (anchor) {
                if (step) {
                    target = anchor.index + direction
                    if (target < 0 || target >= history.count) return true
                } else {
                    target = anchor.index
                    const row = history.itemAt(target)
                    if (anchor.part.operation === "toggle_body" && row.bodyExpanded && pageThroughBody(row, direction))
                        return true
                    const origin = row.y
                    for (let index = target + direction; index >= 0 && index < history.count; index += direction) {
                        const distance = Math.abs(history.itemAt(index).y - origin)
                        if (target !== anchor.index && distance > scroll.contentItem.height) break
                        target = index
                    }
                }
            } else if (direction < 0) return true
        }
        focusHistoryRow(target)
        return true
    }

    component CenterButton: Button {
        id: button
        required property string operation
        property string ticket: ""
        property string key: ""
        property bool revealOnFocus: false
        property bool wrapLabel: false
        property var pressedIntent: null
        property bool trackingPointer: false
        function clearPress() {
            pressedIntent = null
            trackingPointer = false
        }
        readonly property rect pointerBounds: {
            if (!trackingPointer) return Qt.rect(0, 0, 0, 0)
            // Include movement of the native popup and the scrolling ancestors.
            let x = center.parentPosition.x
            let y = center.parentPosition.y
            for (let item = button; item && item !== centerContent; item = item.parent) {
                x += item.x
                y += item.y
            }
            return Qt.rect(x, y, width, height)
        }
        enabled: center.controller.centerAvailable
        Accessible.pressed: pressedIntent !== null
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => { event.accepted = center.navigateHistory(event) }
        onPressed: {
            const capture = center.bridge.capturePopupInput()
            const pointer = center.bridge.popupCaptureTrigger(capture) === 2 // Primary button pair
            center.bridge.releasePopupCapture(capture)
            const opening = capture ? center.bridge.windowMenuOpening(center) : ""
            // Establish the bounds before arming. Only a held pointer needs
            // to observe the ancestors while history scrolls.
            trackingPointer = pointer && !!opening
            pressedIntent = opening ? {opening, pointer, operation, ticket, key} : null
        }
        onPointerBoundsChanged: if (pressedIntent?.pointer) pressedIntent = null
        onCanceled: clearPress()
        onClicked: {
            const intent = pressedIntent
            clearPress()
            if (intent && intent.opening === center.bridge.windowMenuOpening(center)
                    && intent.operation === operation && intent.ticket === ticket && intent.key === key)
                center.controller.centerAction(center, operation, ticket, key, false)
        }
        Accessible.onPressAction: {
            if (enabled) center.controller.centerAction(center, operation, ticket, key, true)
        }
        onActiveFocusChanged: {
            // A pointer has already reached the button. Keep it under that press.
            if (activeFocus && revealOnFocus && focusReason !== Qt.MouseFocusReason)
                Qt.callLater(center.reveal, button)
            if (!activeFocus) {
                clearPress()
                Qt.callLater(center.restoreFocus)
            }
        }
        background: Rectangle {
            radius: Math.min(height / 2, theme.tokens.radius.large)
            color: button.down || button.visualFocus || button.hovered
                ? theme.tokens.colors.selection : theme.tokens.colors.surface
            border.width: button.visualFocus ? 2 : theme.highContrast ? 1 : 0
            border.color: button.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Label {
            text: button.text
            textFormat: Text.PlainText
            color: button.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
            elide: button.wrapLabel ? Text.ElideNone : Text.ElideRight
            wrapMode: button.wrapLabel ? Text.Wrap : Text.NoWrap
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    component MonthAction: ToolButton {
        id: action
        property int direction: 0
        Layout.preferredWidth: direction ? 28 : Math.max(50, caption.implicitWidth + 16)
        Layout.preferredHeight: 26
        padding: 0
        Accessible.name: text
        Keys.onPressed: event => { event.accepted = center.calendarKey(event) }
        onClicked: center.monthOffset = direction ? center.monthOffset + direction : 0
        background: Rectangle {
            radius: height / 2
            color: action.down || action.hovered || action.visualFocus
                ? theme.tokens.colors.selection : theme.tokens.colors.surface
            border.width: action.visualFocus ? 2 : theme.highContrast ? 1 : 0
            border.color: action.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Item {
            PanelSymbol {
                visible: action.direction !== 0
                anchors.centerIn: parent
                glyph: "disclosure"
                rotation: action.direction < 0 ? 180 : 0
                ink: theme.tokens.colors.text
            }
            Label {
                id: caption
                visible: !action.direction
                anchors.centerIn: parent
                text: action.text
                color: theme.tokens.colors.text
                font.pixelSize: theme.tokens.font.small
            }
        }
    }

    component WeekStrip: Rectangle {
        id: week
        property bool expanded: false
        radius: theme.tokens.radius.large
        CalendarPalette { id: calendarColors }
        color: theme.tokens.colors.surface
        gradient: theme.highContrast ? null : cardTint
        Gradient {
            id: cardTint
            GradientStop { position: 0; color: calendarColors.dark ? "#ee303239" : "#f5ffffff" }
            GradientStop { position: 1; color: calendarColors.dark ? "#e51c1e24" : "#e2f5f7fd" }
        }
        border.color: theme.highContrast ? theme.tokens.colors.border
            : calendarColors.dark ? "#48ffffff" : "#adffffff"
        readonly property var region: center.clockSource?.region ?? Qt.locale()
        readonly property int current: center.clockSource?.weekIndex ?? -1
        Accessible.role: Accessible.StaticText
        Accessible.name: expanded ? "" : center.clockSource?.fullDate ?? ""
        RowLayout {
            visible: week.expanded
            x: 12
            y: 5
            width: parent.width - 20
            spacing: 4
            Label {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                text: center.month?.heading ?? ""
                font.bold: true
                color: theme.tokens.colors.text
                elide: Text.ElideRight
                Accessible.role: Accessible.Heading
            }
            MonthAction { direction: -1; text: qsTr("Previous month") }
            MonthAction { text: qsTr("Today") }
            MonthAction { direction: 1; text: qsTr("Next month") }
        }
        Row {
            anchors.fill: parent
            anchors.margins: 4
            anchors.topMargin: 4 + (week.expanded ? center.monthHeader : 0)
            Repeater {
                model: 7
                Item {
                    id: weekCell
                    required property int index
                    width: parent.width / 7
                    height: parent.height
                    readonly property bool current: index === week.current
                    readonly property date day: center.clockSource?.weekDay(index) ?? new Date()
                    Text {
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: 2
                        width: parent.width - 2
                        horizontalAlignment: Text.AlignHCenter
                        fontSizeMode: Text.HorizontalFit
                        minimumPixelSize: 8
                        elide: Text.ElideRight
                        text: parent.day.toLocaleDateString(week.region, "ddd")
                        font.pixelSize: theme.tokens.font.caption
                        font.bold: parent.current && !center.monthOffset
                        color: calendarColors.secondary
                        Accessible.ignored: true
                    }
                    Repeater {
                        model: week.expanded && center.month ? center.month.weeks : 1
                        Rectangle {
                            required property int index
                            readonly property int offset: index * 7 + weekCell.index
                            readonly property bool today: week.expanded && center.month
                                ? center.month.days[offset] === center.month.day : weekCell.current
                            anchors.horizontalCenter: parent.horizontalCenter
                            y: 20 + Math.floor((28 - height) / 2) + center.monthPitch * index
                            width: week.expanded ? Math.min(28, center.monthPitch) : 28
                            height: width
                            radius: width / 2
                            color: today ? calendarColors.marker : "transparent"
                            Text {
                                anchors.centerIn: parent
                                text: week.expanded && center.month ? center.month.dayLabels[parent.offset]
                                    : weekCell.day.toLocaleDateString(week.region, "d")
                                font.pixelSize: theme.tokens.font.control
                                font.bold: parent.today
                                color: parent.today ? calendarColors.markerText
                                    : week.region.weekDays.includes(weekCell.day.getDay())
                                        ? theme.tokens.colors.text : calendarColors.secondary
                                Accessible.ignored: true
                            }
                        }
                    }
                }
            }
        }
    }

    readonly property int frameRadius: theme.highContrast || scrollHeader || width < 360
        ? theme.tokens.radius.panel : theme.tokens.radius.large + padding
    readonly property int presentedRadius: visible ? frameRadius : 0
    onPresentedRadiusChanged: bridge.setPopupRadius("notifications", presentedRadius)
    background: PopupBackdrop {
        appearance: theme
        radius: center.frameRadius
        reflectedEdge: true
    }
    contentItem: ColumnLayout {
        id: centerContent
        spacing: theme.tokens.space.sm
        Keys.onPressed: event => { event.accepted = center.searchShortcut(event) }
        Item {
            id: fixedHeader
            // Keep the header inside the native inset even when the two
            // translated actions request more than a narrow output allows.
            Layout.maximumWidth: center.widthLimit - center.leftPadding - center.rightPadding
            visible: !center.scrollHeader
            Layout.fillWidth: true
            Layout.alignment: Qt.AlignTop
            Layout.preferredHeight: header.implicitHeight
            Layout.fillHeight: emptyState.visible
        }
        ColumnLayout {
            id: header
            readonly property Item slot: center.scrollHeader ? scrollingHeader : fixedHeader
            onSlotChanged: {
                // Moving the editor across the ScrollView focus scope can
                // leave keyboard input on the empty popup or scroll view.
                const target = center.opened && center.searchOpen ? center.nativeMenuWindow?.activeFocusItem : null
                const editing = target === searchField || target === clearQuery
                const reason = editing && target.visualFocus ? Qt.TabFocusReason : Qt.OtherFocusReason
                parent = slot
                if (!editing) return
                const current = center.nativeMenuWindow?.activeFocusItem
                if ((current === centerContent.parent || current === scroll) && center.bridge.windowMenuFocused(center))
                    target.forceActiveFocus(reason)
            }
            anchors.fill: parent
            spacing: theme.tokens.space.sm
            RowLayout {
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    id: centerTitle
                    text: qsTr("Notifications")
                    elide: Text.ElideRight
                    Accessible.role: Accessible.Heading
                    color: theme.tokens.colors.text
                    font.pixelSize: theme.tokens.font.subtitle
                    font.bold: true
                }
                CenterButton {
                    visible: !center.searchOpen
                    id: quietHour
                    text: qsTr("Quiet for 1 hour")
                    Accessible.name: qsTr("Turn on Do Not Disturb for 1 hour")
                    revealOnFocus: center.scrollHeader
                    operation: "quiet_hour"
                }
                ToolButton {
                    id: searchButton
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    padding: 0
                    background: Rectangle {
                        radius: height / 2
                        color: searchButton.hovered || searchButton.down || center.searchOpen
                            ? theme.tokens.colors.selection : theme.tokens.colors.surface
                        border.width: searchButton.visualFocus ? 2 : theme.highContrast ? 1 : 0
                        border.color: searchButton.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                    }
                    contentItem: Item {
                        PanelSymbol {
                            anchors.centerIn: parent
                            glyph: "search"
                            ink: searchButton.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
                        }
                    }
                    Accessible.name: qsTr("Search notifications")
                    enabled: center.controller.centerAvailable
                    onClicked: center.openSearch()
                    Accessible.onPressAction: center.openSearch()
                    onActiveFocusChanged: if (activeFocus && center.scrollHeader) Qt.callLater(center.reveal, searchButton)
                }
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: theme.tokens.space.sm
                visible: !center.scrollHeader || !center.searchOpen
                CenterButton {
                    id: quietButton
                    revealOnFocus: center.scrollHeader
                    text: qsTr("Do Not Disturb")
                    horizontalPadding: 8
                    contentItem: Row {
                        spacing: 7
                        Item {
                            visible: !center.canExpand || center.widthLimit >= 330
                            width: 18
                            height: 18
                            PanelSymbol {
                                anchors.centerIn: parent
                                glyph: "notifications"
                                quiet: true
                                ink: theme.tokens.colors.text
                            }
                        }
                        Label {
                            anchors.verticalCenter: parent.verticalCenter
                            text: quietButton.text
                            color: theme.tokens.colors.text
                        }
                        Luma.SwitchIndicator {
                            appearance: theme
                            checked: center.controller.doNotDisturb
                            canAnimate: center.opened
                            anchors.verticalCenter: parent.verticalCenter
                            width: 30
                            height: 18
                        }
                    }
                    Accessible.name: qsTr("Do Not Disturb")
                    Accessible.role: Accessible.CheckBox
                    Accessible.checkable: true
                    Accessible.checked: center.controller.doNotDisturb
                    operation: center.controller.doNotDisturb ? "resume" : "quiet"
                    Item {
                        id: quietStatus
                        anchors.fill: parent
                        visible: false
                        Accessible.name: center.quietAnnouncement
                        Accessible.role: Accessible.Notification
                        Accessible.focusable: false
                    }
                }
                Item { Layout.fillWidth: true }
                ToolButton {
                    id: monthButton
                    visible: center.canExpand
                    Layout.minimumWidth: 0
                    Layout.preferredHeight: 26
                    text: center.monthOpen ? qsTr("Show week") : center.month?.heading ?? ""
                    Keys.onPressed: event => { event.accepted = center.calendarKey(event) }
                    Accessible.name: text
                    Accessible.checkable: true
                    Accessible.checked: center.monthOpen
                    onClicked: center.monthOpen = !center.monthOpen
                    background: Rectangle {
                        radius: height / 2
                        color: monthButton.hovered || monthButton.down || monthButton.visualFocus
                            ? theme.tokens.colors.selection : "transparent"
                        border.width: monthButton.visualFocus ? 2 : 0
                        border.color: theme.tokens.colors.focus
                    }
                    contentItem: Label {
                        text: monthButton.text
                        color: theme.tokens.colors.text
                        font.weight: Font.DemiBold
                        verticalAlignment: Text.AlignVCenter
                        rightPadding: 20
                        elide: Text.ElideRight
                        PanelSymbol {
                            anchors.centerIn: parent
                            anchors.horizontalCenterOffset: parent.width / 2 - 9
                            glyph: "disclosure"
                            ink: theme.tokens.colors.muted
                            rotation: center.monthOpen ? -90 : 90
                        }
                    }
                }
                CenterButton {
                    visible: center.controller.hasHistory
                    text: qsTr("Clear history")
                    revealOnFocus: center.scrollHeader
                    operation: "clear"
                    enabled: center.controller.centerAvailable && center.controller.hasHistory && !center.controller.filtering
                    onEnabledChanged: if (!enabled && activeFocus && quietButton.enabled) quietButton.forceActiveFocus()
                }
            }
            Label {
                Layout.fillWidth: true
                visible: center.controller.quietUntilMs > 0 && !center.searchOpen
                text: visible ? qsTr("Do Not Disturb until %1").arg(
                    Qt.formatTime(new Date(center.controller.quietUntilMs), "HH:mm")) : ""
                color: theme.tokens.colors.muted
                wrapMode: Text.WordWrap
            }
            Rectangle {
                visible: center.searchOpen
                Layout.fillWidth: true
                implicitHeight: 32
                radius: height / 2
                color: theme.tokens.colors.surface
                border.width: searchField.activeFocus ? 2 : 1
                border.color: searchField.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                PanelSymbol {
                    anchors.left: parent.left
                    anchors.leftMargin: 10
                    anchors.verticalCenter: parent.verticalCenter
                    glyph: "search"
                    ink: theme.tokens.colors.muted
                }
                TextField {
                    id: searchField
                    anchors.fill: parent
                    anchors.leftMargin: 29
                    anchors.rightMargin: clearQuery.visible ? 32 : 10
                    background: null
                    color: theme.tokens.colors.text
                    placeholderTextColor: theme.tokens.colors.muted
                    placeholderText: qsTr("Filter notifications")
                    Accessible.name: placeholderText
                    maximumLength: 256
                    selectByMouse: true
                    onTextChanged: center.controller.filterHistory(text)
                    onActiveFocusChanged: if (activeFocus && center.scrollHeader && focusReason !== Qt.MouseFocusReason)
                        Qt.callLater(center.reveal, searchField)
                    Keys.onPressed: event => {
                        if (center.searchShortcut(event)) event.accepted = true
                        else if (event.modifiers & Qt.MetaModifier) Luma.TextCommands.handle(searchField, event)
                        else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Down) {
                            center.focusHistoryRow(0)
                            event.accepted = true
                        }
                    }
                }
                ToolButton {
                    id: clearQuery
                    visible: searchField.length > 0
                    anchors.verticalCenter: parent.verticalCenter
                    anchors.right: parent.right
                    anchors.rightMargin: 3
                    width: 26
                    height: 26
                    Accessible.name: qsTr("Clear search")
                    onActiveFocusChanged: if (activeFocus && center.scrollHeader && focusReason !== Qt.MouseFocusReason)
                        Qt.callLater(center.reveal, clearQuery)
                    onClicked: {
                        searchField.clear()
                        searchField.forceActiveFocus(Qt.ShortcutFocusReason)
                    }
                    background: Rectangle {
                        radius: height / 2
                        color: clearQuery.hovered || clearQuery.down ? theme.tokens.colors.selection : "transparent"
                        border.width: clearQuery.visualFocus ? 2 : 0
                        border.color: theme.tokens.colors.focus
                    }
                    contentItem: Item {
                        PanelSymbol {
                            anchors.centerIn: parent
                            glyph: "close"
                            ink: theme.tokens.colors.muted
                        }
                    }
                }
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: center.controller.preferenceError === "save_failed"
                    ? qsTr("Could not save Do Not Disturb. The change applies to this session.")
                    : center.controller.preferenceError === "load_failed"
                        ? qsTr("Could not load Do Not Disturb. It is off until you change it.") : ""
                color: theme.tokens.colors.errorStrong
                wrapMode: Text.WordWrap
                onTextChanged: if (text.length && center.opened) Accessible.announce(text, Accessible.Polite)
            }
            Label {
                id: emptyState
                readonly property bool illustrated: !center.scrollHeader && height >= 76
                readonly property bool showWeek: illustrated && center.clockSource !== null
                    && center.controller.centerAvailable && !center.searchOpen && height >= 94
                readonly property int extra: center.monthOpen ? center.monthExtra : 0
                topPadding: showWeek ? 70 + extra : illustrated ? 50 : 0
                Loader {
                    active: emptyState.visible && emptyState.showWeek
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: Math.round((parent.height - height) / 2) - 14
                    width: parent.width
                    height: 60 + emptyState.extra
                    sourceComponent: WeekStrip { expanded: center.monthOpen }
                }
                Rectangle {
                    visible: emptyState.illustrated && !emptyState.showWeek
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: Math.round((parent.height - height) / 2) - 12
                    width: 44
                    height: width
                    radius: width / 2
                    color: theme.highContrast ? theme.tokens.colors.surface
                        : theme.scheme === "dark" ? "#21ffffff" : "#70ffffff"
                    border.width: 1
                    border.color: theme.highContrast ? theme.tokens.colors.border
                        : theme.scheme === "dark" ? "#30ffffff" : "#abffffff"
                    PanelSymbol {
                        anchors.centerIn: parent
                        scale: 27 / width
                        glyph: center.controller.filtering ? "search" : "notifications"
                        quiet: center.controller.doNotDisturb
                        ink: theme.tokens.colors.muted
                    }
                }
                Layout.fillWidth: true
                Layout.fillHeight: visible && !center.scrollHeader
                // The controller knows an empty inbox before the native grab.
                // Do not wait for the deferred history model to lay out the week.
                visible: !center.controller.centerAvailable || !center.controller.hasNotices
                    || (center.historyMounted && history.count === 0)
                text: !center.controller.centerAvailable ? qsTr("Notifications unavailable")
                    : center.controller.filtering ? qsTr("No matching notifications") : qsTr("No notifications")
                color: theme.tokens.colors.muted
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
                onVisibleChanged: if (visible && center.searchOpen && center.controller.filtering)
                    Accessible.announce(text, Accessible.Polite)
            }
        }
        ScrollView {
            id: scroll
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: center.scrollHeader || (center.controller.centerAvailable && history.count > 0)
            clip: true
            focusPolicy: Qt.NoFocus
            contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            onHeightChanged: Qt.callLater(center.revealFocusedHistory)
            onContentHeightChanged: Qt.callLater(center.revealFocusedHistory)
            Column {
                width: scroll.availableWidth
                spacing: theme.tokens.space.xs
                Item {
                    id: scrollingHeader
                    visible: center.scrollHeader
                    width: parent.width
                    height: header.implicitHeight
                }
                Loader {
                    // Scroll the week with history so it never pins a notification off screen.
                    active: center.clockSource !== null && !center.searchOpen && history.count > 0
                        && center.controller.centerAvailable && scroll.height >= 160
                    visible: active
                    width: parent.width
                    height: 60
                    sourceComponent: WeekStrip {}
                }
                Repeater {
                    id: history
                    model: center.historyMounted ? center.controller.historyModel : null
                    onCountChanged: center.diagnosticsChanged()
                    delegate: ColumnLayout {
                        id: row
                        width: parent.width
                        spacing: theme.tokens.space.xs
                        required property var notificationInfo
                        readonly property string title: notificationInfo.title || qsTr("Untitled notification")
                        readonly property string criticalLabel: notificationInfo.critical === true ? qsTr("Critical") : ""
                        readonly property string applicationName: notificationInfo.application || qsTr("Unknown application")
                        readonly property int groupCount: notificationInfo.group_count || 0
                        readonly property bool collapsed: notificationInfo.collapsed === true
                        readonly property bool bodyExpanded: notificationInfo.body_expanded === true
                        readonly property double receivedAt: notificationInfo.received_at_ms || 0
                        readonly property date receivedTime: new Date(receivedAt)
                        function focusPart(item) {
                            if (item === clearGroup) {
                                return {operation: "clear_group", application: row.notificationInfo.application}
                            }
                            if (item === dismissGroup) {
                                return {operation: "dismiss_group", application: row.notificationInfo.application}
                            }
                            if (item === groupToggle) {
                                return {operation: "toggle_group", application: row.notificationInfo.application}
                            }
                            if (item === summary) return {operation: "summary"}
                            if (item === removeButton) return {operation: "dismiss"}
                            if (item === bodyToggle) return {operation: "toggle_body"}
                            for (let index = 0; index < noticeActions.count; ++index) {
                                const action = noticeActions.itemAt(index)
                                if (action && item === action) return {operation: "invoke", key: action.key}
                            }
                            return null
                        }
                        function focusTarget(part) {
                            if (part.operation === "clear_group" && clearGroup.visible && clearGroup.enabled) return clearGroup
                            if (part.operation === "dismiss_group" && dismissGroup.visible && dismissGroup.enabled) return dismissGroup
                            if ((part.operation === "toggle_group" || row.collapsed) && groupToggle.visible) return groupToggle
                            if (part.operation === "dismiss" && removeButton.enabled) return removeButton
                            if (part.operation === "toggle_body" && bodyToggle.visible && bodyToggle.enabled) return bodyToggle
                            if (part.operation === "invoke") {
                                for (let index = 0; index < noticeActions.count; ++index) {
                                    const action = noticeActions.itemAt(index)
                                    if (action && action.enabled && action.key === part.key) return action
                                }
                            }
                            return summary
                        }
                        Item {
                            id: groupHeader
                            Layout.fillWidth: true
                            Layout.topMargin: theme.tokens.space.sm
                            visible: row.notificationInfo.heading
                            readonly property int layers: row.collapsed ? Math.min(2, row.groupCount - 1) : 0
                            readonly property int inset: row.collapsed ? theme.tokens.space.sm : 0
                            implicitHeight: groupControls.implicitHeight + 2 * inset + layers * 4

                            // Only draw the edges of additional cards. Hidden
                            // notifications must not expose titles or actions.
                            Repeater {
                                model: row.collapsed ? groupHeader.layers + 1 : 0
                                Rectangle {
                                    required property int index
                                    readonly property int depth: groupHeader.layers - index
                                    x: depth * 9
                                    y: depth * 4
                                    width: parent.width - 2 * x
                                    height: groupControls.implicitHeight + 2 * groupHeader.inset
                                    radius: theme.tokens.radius.large
                                    color: theme.tokens.colors.surface
                                    opacity: theme.highContrast ? 1 : 0.94 - depth * 0.21
                                    border.color: theme.highContrast ? theme.tokens.colors.border
                                        : theme.scheme === "dark" ? "#40ffffff" : "#260b1526"
                                    Accessible.ignored: true
                                }
                            }
                            RowLayout {
                                id: groupControls
                                x: groupHeader.inset
                                y: groupHeader.inset
                                width: parent.width - 2 * x
                                spacing: theme.tokens.space.sm
                                NotificationBadge {
                                    visible: center.width >= 360
                                    sourceLabel: row.notificationInfo.application || ""
                                    dockFiles: row.notificationInfo.dock_files === true
                                    controller: center.controller
                                    size: 22
                                }
                                Label {
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    text: row.applicationName
                                    textFormat: Text.PlainText
                                    elide: Text.ElideRight
                                    Accessible.role: Accessible.Heading
                                    color: row.collapsed ? theme.tokens.colors.text : theme.tokens.colors.muted
                                    font.bold: true
                                }
                                CenterButton {
                                    id: groupToggle
                                    visible: row.groupCount > 1
                                    text: String(row.groupCount)
                                    contentItem: Row {
                                        spacing: theme.tokens.space.xxs
                                        Label {
                                            text: groupToggle.text
                                            color: groupToggle.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
                                            anchors.verticalCenter: parent.verticalCenter
                                            Accessible.ignored: true
                                        }
                                        Item {
                                            width: 12
                                            height: 16
                                            anchors.verticalCenter: parent.verticalCenter
                                            PanelSymbol {
                                                anchors.centerIn: parent
                                                glyph: "disclose"
                                                rotation: row.collapsed ? 0 : 90
                                                Behavior on rotation {
                                                    enabled: !theme.reduceMotion
                                                    NumberAnimation {
                                                        duration: theme.tokens.motion.control
                                                        easing.type: Easing.OutCubic
                                                        onRunningChanged: if (running) {
                                                            center.foldAnimations++
                                                            center.diagnosticsChanged()
                                                        }
                                                    }
                                                }
                                                ink: groupToggle.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
                                            }
                                        }
                                    }
                                    Accessible.name: row.collapsed
                                        ? qsTr("Expand %1 notifications").arg(row.applicationName)
                                        : qsTr("Collapse %1 notifications").arg(row.applicationName)
                                    Accessible.description: qsTr("%n notifications", "", row.groupCount)
                                    revealOnFocus: true
                                    operation: "toggle_group"
                                    key: row.notificationInfo.application
                                }
                                CenterButton {
                                    id: clearGroup
                                    visible: ticket.length > 0
                                    text: qsTr("Clear")
                                    Accessible.name: qsTr("Clear %1 history").arg(row.applicationName)
                                    revealOnFocus: true
                                    operation: "clear_group"
                                    ticket: row.notificationInfo.history_ticket || ""
                                }
                                CenterButton {
                                    id: dismissGroup
                                    visible: ticket.length > 0
                                    text: qsTr("Dismiss")
                                    Accessible.name: qsTr("Dismiss %1 notifications").arg(row.applicationName)
                                    revealOnFocus: true
                                    operation: "dismiss_group"
                                    ticket: row.notificationInfo.dismiss_ticket || ""
                                }
                            }
                        }
                        Rectangle {
                            Layout.fillWidth: true
                            visible: !row.collapsed
                            implicitHeight: message.implicitHeight + 2 * theme.tokens.space.sm
                            radius: theme.tokens.radius.large
                            readonly property color surface: theme.tokens.colors.surface
                            color: theme.highContrast ? surface : Qt.rgba(surface.r, surface.g, surface.b, 0.72)
                            border.width: summary.activeFocus ? 2 : 1
                            border.color: summary.activeFocus ? theme.tokens.colors.focus
                                : theme.highContrast ? theme.tokens.colors.border : "#40ffffff"
                            Text {
                                id: bodyMeasure
                                visible: false
                                width: message.width
                                font: bodyText.font
                                text: row.notificationInfo.body
                                textFormat: Text.PlainText
                                wrapMode: Text.Wrap
                                maximumLineCount: 3
                                elide: Text.ElideRight
                                Accessible.ignored: true
                            }
                            ColumnLayout {
                                id: message
                                anchors.fill: parent
                                anchors.margins: theme.tokens.space.sm
                                anchors.leftMargin: center.width >= 360 ? theme.tokens.space.xl : theme.tokens.space.sm
                                anchors.rightMargin: anchors.leftMargin
                                spacing: theme.tokens.space.xs
                                RowLayout {
                                    Layout.fillWidth: true
                                    Item {
                                        id: summary
                                        Layout.fillWidth: true
                                        implicitHeight: summaryTitle.implicitHeight
                                        activeFocusOnTab: true
                                        Keys.priority: Keys.BeforeItem
                                        Keys.onPressed: event => { event.accepted = center.navigateHistory(event) }
                                        Accessible.role: Accessible.StaticText
                                        Accessible.focusable: true
                                        Accessible.name: [row.criticalLabel, row.notificationInfo.application,
                                                          row.title, row.notificationInfo.body]
                                            .filter(part => part && part.trim().length).join(". ")
                                        Accessible.description: row.receivedAt
                                            ? qsTr("Received %1").arg(Qt.formatDateTime(row.receivedTime, "yyyy-MM-dd HH:mm:ss"))
                                            : ""
                                        onActiveFocusChanged: {
                                            if (activeFocus) Qt.callLater(center.reveal, summary)
                                            else Qt.callLater(center.restoreFocus)
                                        }
                                        Label {
                                            id: summaryTitle
                                            anchors.fill: parent
                                            text: row.title
                                            textFormat: Text.PlainText
                                            elide: Text.ElideRight
                                            font.bold: true
                                            color: theme.tokens.colors.text
                                        }
                                    }
                                    Label {
                                        text: row.criticalLabel
                                        visible: text.length > 0
                                        color: theme.tokens.colors.errorStrong
                                        font.pixelSize: theme.tokens.font.caption
                                        font.bold: true
                                        Accessible.ignored: true
                                    }
                                    Label {
                                        visible: row.receivedAt > 0
                                        Layout.maximumWidth: center.width / 3
                                        text: visible ? historyClock.label(row.receivedTime) : ""
                                        font.features: { "tnum": 1 }
                                        elide: Text.ElideRight
                                        color: theme.tokens.colors.muted
                                        font.pixelSize: theme.tokens.font.caption
                                        Accessible.ignored: true
                                    }
                                    CenterButton {
                                        id: removeButton
                                        padding: 0
                                        contentItem: Item {
                                            PanelSymbol {
                                                anchors.centerIn: parent
                                                glyph: "dismiss"
                                                ink: removeButton.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
                                            }
                                        }
                                        Layout.preferredWidth: 28
                                        Layout.preferredHeight: 26
                                        Accessible.name: qsTr("Remove %1").arg(row.title)
                                        revealOnFocus: true
                                        operation: "dismiss"
                                        ticket: row.notificationInfo.ticket
                                    }
                                }
                                CenterButton {
                                    id: bodyToggle
                                    visible: bodyText.visible && (row.bodyExpanded || bodyMeasure.truncated)
                                    text: row.bodyExpanded ? qsTr("Show less") : qsTr("Show full message")
                                    Accessible.name: row.bodyExpanded ? qsTr("Show less of %1").arg(row.title)
                                        : qsTr("Show full message for %1").arg(row.title)
                                    revealOnFocus: true
                                    operation: "toggle_body"
                                    ticket: row.notificationInfo.ticket
                                }
                                Label {
                                    id: bodyText
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    visible: text.length > 0
                                    text: row.notificationInfo.body
                                    textFormat: Text.PlainText
                                    wrapMode: Text.Wrap
                                    maximumLineCount: row.bodyExpanded ? 2147483647 : 3
                                    elide: row.bodyExpanded ? Text.ElideNone : Text.ElideRight
                                    color: theme.tokens.colors.text
                                }
                                GridLayout {
                                    Layout.fillWidth: true
                                    visible: noticeActions.count > 0
                                    columns: center.width < 360 ? 1 : Math.max(1, noticeActions.count)
                                    rowSpacing: theme.tokens.space.xs
                                    columnSpacing: theme.tokens.space.xs
                                    Repeater {
                                        id: noticeActions
                                        model: row.notificationInfo.actions
                                        CenterButton {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            Layout.minimumWidth: 0
                                            Layout.preferredWidth: 100
                                            text: modelData.label || qsTr("Open")
                                            wrapLabel: true
                                            revealOnFocus: true
                                            operation: "invoke"
                                            ticket: row.notificationInfo.ticket
                                            key: modelData.key
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
