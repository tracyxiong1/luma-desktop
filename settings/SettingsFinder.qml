import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var entries
    required property var settingsWindow
    signal openResult(string section, Item destination, Item navigation)

    readonly property string query: field.text.trim().toLowerCase()
    readonly property bool searching: query.length > 0
    readonly property var matches: {
        if (!searching) return []
        const terms = query.split(/\s+/)
        const ranked = []
        entries.forEach((entry, index) => {
            if (!entry.navigation.visible || entry.available === false) return
            const label = entry.title.toLowerCase()
            const corpus = label + " " + entry.navigation.text.toLowerCase() + " " + entry.keywords
            if (!terms.every(term => corpus.includes(term))) return
            const rank = label === query ? 0 : label.startsWith(query) ? 1
                        : terms.every(term => label.includes(term)) ? 2 : 3
            ranked.push({entry: entry, index: index, rank: rank})
        })
        ranked.sort((a, b) => a.rank - b.rank || a.index - b.index)
        return ranked.map(row => row.entry)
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
        if (entry && matches.some(current => current.title === entry.title && current.section === entry.section))
            openResult(entry.section, entry.destination || null, entry.navigation)
    }
    function navigate(delta) {
        if (list.count > 0) {
            list.currentIndex = (list.currentIndex + delta + list.count) % list.count
            list.positionViewAtIndex(list.currentIndex, ListView.Contain)
        }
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
    TextField {
        id: field
        Layout.fillWidth: true
        Layout.leftMargin: theme.tokens.space.page
        Layout.rightMargin: theme.tokens.space.page
        Layout.topMargin: theme.tokens.space.sm
        Layout.bottomMargin: theme.tokens.space.sm
        placeholderText: "Find a setting"
        Accessible.name: "Find a setting"
        selectByMouse: true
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
        text: "No matching settings."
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
            Accessible.name: category === modelData.title ? modelData.title : modelData.title + ", " + category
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
