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
    readonly property bool searching: query.length > 0
    readonly property bool feedbackActive: searching && settingsWindow.active && !field.inputMethodComposing
                                          && (field.activeFocus || list.activeFocus)
    readonly property var matches: {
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
    onQueryChanged: {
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

    function clearSearch() { field.clear() }
    function focusSearch() {
        field.forceActiveFocus(Qt.ShortcutFocusReason)
        field.selectAll()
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
            visible: searching, empty: empty.visible, list_focused: list.activeFocus, rows: rows}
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
                message = count === 1 ? qsTr("1 matching setting.") : qsTr("%1 matching settings.").arg(count)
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
        TextField {
            id: field
            Layout.minimumWidth: 0
            Layout.fillWidth: true
            leftPadding: 28
            rightPadding: 9
            background: Rectangle {
                implicitHeight: root.settingsWindow.height < 180 ? 24 : 29
                radius: theme.highContrast ? 9 : height / 2
                color: field.activeFocus || theme.highContrast || root.sectionsAvailable
                    ? theme.tokens.colors.surface : theme.scheme === "dark" ? "#38000000" : "#aaffffff"
                border.width: field.activeFocus ? 2 : 1
                border.color: field.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                Rectangle {
                    x: 10
                    y: Math.round((parent.height - 12) / 2)
                    width: 10
                    height: 10
                    radius: 5
                    color: "transparent"
                    border.width: 1.5
                    border.color: theme.tokens.colors.muted
                    Rectangle {
                        x: 8
                        y: 8
                        width: 6
                        height: 2
                        radius: 1
                        rotation: 45
                        transformOrigin: Item.Left
                        color: parent.border.color
                    }
                }
            }
            placeholderText: qsTr("Find a setting")
            Accessible.name: qsTr("Find a setting")
            selectByMouse: true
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
        model: root.matches
        onModelChanged: {
            currentIndex = count > 0 ? 0 : -1
            positionViewAtBeginning()
        }
        clip: true
        activeFocusOnTab: visible
        keyNavigationEnabled: true
        keyNavigationWraps: true
        Accessible.role: Accessible.List
        Accessible.name: "Matching settings"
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
            contentItem: Column {
                spacing: theme.tokens.space.xs
                Label {
                    width: parent.width
                    text: modelData.title
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: theme.tokens.colors.text
                }
                Label {
                    visible: row.category !== modelData.title
                    width: parent.width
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
