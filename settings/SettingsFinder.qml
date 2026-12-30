import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var entries
    required property var settingsWindow
    required property Item sidebarSearchSlot
    property bool sectionsAvailable: false
    readonly property alias sectionsButton: sections
    signal sectionsRequested()
    signal openResult(var entry)

    readonly property string query: field.text.trim().toLowerCase()
    // Keep only keys from the settings catalogue. Never store search terms
    // or a control object that could go stale after an output change.
    property var recent: []
    property bool recentRequested: false
    readonly property string recentTitle: qsTr("Recent Settings")
    readonly property var recentEntries: {
        const result = []
        for (const key of recent) {
            const entry = entries.find(item => item.section === key.section && item.available !== false
                && (!key.title || qsTranslate("Displays", item.title) === key.title))
            if (entry) result.push(key.title ? Object.assign({}, entry, {title: key.title})
                : {section: key.section, title: entry.navigation.Accessible.name, navigation: entry.navigation})
        }
        return result
    }
    readonly property bool showingRecent: recentRequested && !field.length && recentEntries.length > 0
    readonly property bool searching: showingRecent || query.length > 0
    readonly property bool feedbackActive: searching && settingsWindow.active && !field.inputMethodComposing
                                          && (field.activeFocus || list.activeFocus)
    readonly property var matches: {
        if (showingRecent) return recentEntries
        if (!searching) return []
        const terms = query.split(/\s+/)
        const ranked = []
        entries.forEach((entry, index) => {
            if (entry.available === false) return
            const title = qsTranslate("Displays", entry.title)
            const label = title.toLowerCase()
            const original = entry.title.toLowerCase()
            const corpus = label + " " + original + " " + entry.navigation.text.toLowerCase() + " " + entry.keywords
            if (!terms.every(term => corpus.includes(term))) return
            const rank = label === query || original === query ? 0 : label.startsWith(query) || original.startsWith(query) ? 1
                        : terms.every(term => label.includes(term) || original.includes(term)) ? 2 : 3
            ranked.push({entry: Object.assign({}, entry, {title: title}), index: index, rank: rank})
        })
        ranked.sort((a, b) => a.rank - b.rank || a.index - b.index)
        return ranked.map(row => row.entry)
    }
    // Avoid repeating the same category and icon on every row of a long
    // single-section result set. Short windows need the space for the list.
    readonly property var sharedSection: !showingRecent && matches.length > 1 && settingsWindow.height >= 240
        && matches.every(item => item.navigation === matches[0].navigation) ? matches[0].navigation : null
    onQueryChanged: updateFeedback()
    onShowingRecentChanged: updateFeedback()
    function updateFeedback() {
        speechStatus.reset()
        if (searching) {
            // Older readers can process queued key presses after the query
            // changes and interrupt a showing-event notification.
            searchFeedback.interval = displays.hasAnnouncementListener() ? 350 : 1200
            searchFeedback.restart()
        } else {
            searchFeedback.stop()
        }
    }

    function remember(section, result) {
        const title = result?.title || ""
        const category = entries.find(item => item.section === section)?.navigation.Accessible.name
        recent = [{section, title}].concat(recent.filter(item =>
            item.section !== section || (item.title || category) !== (title || category))).slice(0, 6)
    }
    function clearSearch() {
        recentRequested = false
        field.clear()
    }
    function focusSearch() {
        field.forceActiveFocus(Qt.ShortcutFocusReason)
        field.selectAll()
        recentRequested = !field.length
    }
    function cancelSearch() {
        clearSearch()
        field.forceActiveFocus(Qt.OtherFocusReason)
    }
    function choose(entry) {
        if (!entry) return
        const current = matches.find(result => result.title === entry.title && result.section === entry.section)
        if (current) openResult(current)
    }
    function resultName(entry) {
        const category = entry.navigation.Accessible.name
        return category === entry.title ? entry.title : qsTr("%1, %2").arg(entry.title).arg(category)
    }
    function navigate(delta) {
        if (list.count < 2) return
        searchFeedback.stop()
        list.currentIndex = (list.currentIndex + delta + list.count) % list.count
        list.positionViewAtIndex(list.currentIndex, ListView.Contain)
        speechStatus.announce(qsTr("%1. %2 of %3")
            .arg(resultName(matches[list.currentIndex])).arg(list.currentIndex + 1).arg(list.count))
    }
    function diagnostics() {
        const rows = []
        for (let index = 0; index < list.count; ++index) {
            const item = list.itemAtIndex(index)
            if (item) rows.push({title: matches[index].title, box: settingsWindow.box(item)})
        }
        return {query: field.text, field: settingsWindow.box(field),
            names: matches.map(entry => entry.title), current: list.currentIndex,
            visible: searching, recent: showingRecent, clear: clearButton.visible ? settingsWindow.box(clearButton) : null, empty: empty.visible,
            list_focused: list.activeFocus, rows: rows}
    }

    spacing: theme.tokens.space.sm
    Timer {
        id: searchFeedback
        onTriggered: {
            if (!root.feedbackActive) return
            const count = root.matches.length
            const selection = root.matches[list.currentIndex]
            let message = empty.text
            if (selection) {
                message = root.showingRecent ? root.recentTitle
                    : count === 1 ? qsTr("1 matching setting.") : qsTr("%1 matching settings.").arg(count)
                message += " " + root.resultName(selection)
            }
            speechStatus.announce(message)
        }
    }
    // Keep a stable first row when the editor returns from the sidebar.
    ColumnLayout {
        id: compactSearch
        visible: root.sectionsAvailable
        Layout.fillWidth: true
    }
    RowLayout {
        // Move the existing editor so its query and selection survive resizing.
        parent: root.sectionsAvailable ? compactSearch : root.sidebarSearchSlot
        Layout.fillWidth: true
        Layout.leftMargin: root.sectionsAvailable ? theme.tokens.space.page : 8
        Layout.rightMargin: Layout.leftMargin
        Layout.topMargin: settingsWindow.height < 180 ? theme.tokens.space.hairline : theme.tokens.space.sm
        Layout.bottomMargin: Layout.topMargin
        ToolButton {
            id: sections
            visible: root.sectionsAvailable
            text: qsTr("Sections")
            Accessible.name: qsTr("Settings sections")
            onClicked: root.sectionsRequested()
        }
        PreferenceSearchField {
            id: field
            Layout.minimumWidth: 0
            Layout.fillWidth: true
            sidebar: !root.sectionsAvailable
            placeholderText: qsTr("Find a setting")
            Accessible.name: qsTr("Find a setting")
            rightPadding: clearButton.visible ? clearButton.width + 4 : 9
            onTextEdited: root.recentRequested = false
            onPressed: event => {
                if (event.button === Qt.LeftButton && !length && !inputMethodComposing)
                    root.recentRequested = true
            }
            ToolButton {
                id: clearButton
                anchors.right: parent.right
                anchors.rightMargin: 2
                anchors.verticalCenter: parent.verticalCenter
                width: 24
                height: Math.min(24, field.height)
                visible: (root.searching || field.length > 0) && !field.inputMethodComposing
                focusPolicy: Qt.NoFocus
                Accessible.name: qsTr("Clear search")
                onClicked: root.cancelSearch()
                background: Item {
                    Rectangle {
                        anchors.centerIn: parent
                        width: 15
                        height: width
                        radius: width / 2
                        color: clearButton.hovered || clearButton.down ? theme.tokens.colors.text : theme.tokens.colors.muted
                        Repeater {
                            model: [45, -45]
                            Rectangle {
                                required property int modelData
                                anchors.centerIn: parent
                                rotation: modelData
                                width: 9
                                height: 1.5
                                radius: 1
                                color: theme.tokens.colors.surface
                            }
                        }
                    }
                }
            }
            KeyNavigation.tab: list.visible ? list : null
            onAccepted: if (!inputMethodComposing) root.choose(root.matches[list.currentIndex])
            Keys.onDownPressed: event => {
                event.accepted = !inputMethodComposing && list.count > 0
                if (event.accepted) root.navigate(1)
            }
            Keys.onUpPressed: event => {
                event.accepted = !inputMethodComposing && list.count > 0
                if (event.accepted) root.navigate(-1)
            }
            Keys.onEscapePressed: event => {
                event.accepted = root.searching && !inputMethodComposing
                if (event.accepted) root.cancelSearch()
            }
            AccessibleSearchStatus {
                id: speechStatus
                anchors.fill: parent
                active: root.feedbackActive
            }
        }
    }
    Label {
        visible: root.showingRecent && root.sectionsAvailable && settingsWindow.height >= 180
        Layout.leftMargin: theme.tokens.space.page
        text: root.recentTitle
        color: theme.tokens.colors.muted
        font.weight: Font.DemiBold
    }
    RowLayout {
        visible: !!root.sharedSection
        Layout.leftMargin: theme.tokens.space.page + 6
        Layout.topMargin: theme.tokens.space.sm
        spacing: theme.tokens.space.sm
        Loader { sourceComponent: root.sharedSection?.artwork ?? null }
        Label {
            text: root.sharedSection?.Accessible.name ?? ""
            color: theme.tokens.colors.muted
            font.weight: Font.DemiBold
        }
    }
    Label {
        id: empty
        visible: root.searching && list.count === 0
        Layout.fillWidth: true
        Layout.fillHeight: true
        Layout.leftMargin: theme.tokens.space.page
        Layout.rightMargin: theme.tokens.space.page
        topPadding: theme.tokens.space.control
        verticalAlignment: Text.AlignTop
        wrapMode: Text.WordWrap
        text: qsTr("No matching settings.")
        color: theme.tokens.colors.muted
    }
    ListView {
        id: list
        visible: root.searching && count > 0
        Layout.fillWidth: true
        Layout.fillHeight: true
        Layout.leftMargin: theme.tokens.space.page
        Layout.rightMargin: theme.tokens.space.page
        Layout.bottomMargin: theme.tokens.space.sm
        // A change in available settings can rebuild the model while the
        // user is navigating. Resolve the old result before ListView resets
        // its index. A new query still starts at the first match.
        property var incoming: root.matches
        property string displayedQuery
        onIncomingChanged: {
            // An empty query can contain selectable Recent Settings.
            const previous = displayedQuery === root.query ? model?.[currentIndex] : null
            const index = previous ? incoming.findIndex(entry =>
                entry.section === previous.section && entry.title === previous.title) : -1
            const offset = contentY - originY
            const row = currentItem
            const scrolledAway = row && (row.y < contentY || row.y + row.height > contentY + height)
            displayedQuery = root.query
            model = incoming
            if (index >= 0 && currentIndex === index && row && row === currentItem) return
            currentIndex = index >= 0 ? index : count ? 0 : -1
            if (index < 0) positionViewAtBeginning()
            else if (scrolledAway) contentY = originY + Math.max(0, Math.min(offset, contentHeight - height))
            else positionViewAtIndex(index, ListView.Contain)
        }
        // Enter acts on the highlighted row even while the field has focus.
        // Keep that row in view on resize unless the user scrolled away.
        property real previousHeight: 0
        onHeightChanged: {
            const before = previousHeight
            previousHeight = height
            if (!visible || !currentItem || moving || height >= before) return
            const top = currentItem.y - contentY
            const bottom = top + currentItem.height
            if (top < 0 || bottom > before || bottom <= height) return
            const index = currentIndex
            const offset = contentY
            Qt.callLater(function() {
                if (visible && !moving && currentIndex === index && contentY === offset)
                    positionViewAtIndex(index, ListView.Contain)
            })
        }
        clip: true
        activeFocusOnTab: visible
        keyNavigationEnabled: true
        keyNavigationWraps: true
        Accessible.role: Accessible.List
        Accessible.name: root.showingRecent ? root.recentTitle : qsTr("Matching settings")
        Keys.onDownPressed: root.navigate(1)
        Keys.onUpPressed: root.navigate(-1)
        Keys.onReturnPressed: root.choose(root.matches[currentIndex])
        Keys.onEnterPressed: root.choose(root.matches[currentIndex])
        Keys.onEscapePressed: root.cancelSearch()
        ScrollBar.vertical: ScrollBar {}
        delegate: ItemDelegate {
            id: row
            required property var modelData
            readonly property string category: modelData.navigation.Accessible.name
            width: ListView.view.width
            activeFocusOnTab: false
            highlighted: ListView.isCurrentItem
            text: modelData.title
            Accessible.role: Accessible.ListItem
            Accessible.name: root.resultName(modelData)
            Accessible.selected: highlighted
            Accessible.onPressAction: root.choose(modelData)
            onClicked: root.choose(modelData)
            background: Rectangle {
                radius: theme.tokens.radius.small
                color: row.highlighted ? theme.tokens.colors.selection
                     : row.hovered ? theme.tokens.colors.surface : theme.tokens.colors.transparent
                border.color: theme.tokens.colors.focus
                border.width: row.highlighted && list.activeFocus ? 2 : 0
            }
            contentItem: RowLayout {
                spacing: theme.tokens.space.sm
                Loader {
                    visible: !root.sharedSection
                    active: visible
                    sourceComponent: row.modelData.navigation.artwork
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: theme.tokens.space.xs
                    Label {
                        Layout.fillWidth: true
                        text: row.modelData.title
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: theme.tokens.colors.text
                    }
                    Label {
                        visible: !root.sharedSection && row.category !== row.modelData.title
                        Layout.fillWidth: true
                        text: row.category
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.pixelSize: theme.tokens.font.small
                        color: theme.tokens.colors.muted
                    }
                }
            }
        }
    }
}
