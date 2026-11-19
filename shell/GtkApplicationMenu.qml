import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Popup {
    id: menu
    required property var bridge
    required property point parentPosition
    readonly property bool explicitPosition: true
    readonly property var source: bridge.gtkMenu
    property string originalWindow: ""
    property string originalTopology: ""
    property var path: []
    readonly property var page: {
        let rows = source.entries
        let title = ""
        for (const index of path) {
            const row = rows[index]
            if (!row || row.kind !== "submenu") return {rows: [], title: ""}
            rows = row.children
            title = row.label
        }
        return {rows: rows, title: title}
    }
    readonly property int depth: path.length
    readonly property int rowCount: page.rows.length
    readonly property int selection: list.currentIndex
    popupType: Popup.Window
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    focus: true
    width: Math.min(350, bridge.outputWidth - 24)
    height: Math.min(page.rows.length * 32 + (depth ? 38 : 0) + padding * 2, 330)
    padding: theme.tokens.space.sm
    Component.onCompleted: bridge.registerPopup(menu)

    function openPair(press, release) {
        if (bridge.beginPopupInput(menu, 0, press, release)) open()
    }
    function openKey() {
        if (bridge.beginPopupInput(menu, 1, bridge.capturePopupInput(), "")) open()
    }
    function openAccessible() {
        if (bridge.beginPopupAccessible(menu)) open()
    }
    function focusRow(index) {
        if (!visible) return
        if (page.rows[index]?.kind === "heading")
            index = page.rows.findIndex(row => row.kind !== "heading")
        list.currentIndex = index
        list.forceActiveFocus()
    }
    function openSubmenu(index) {
        const identity = page.rows[index]?.menu_id
        if (identity !== undefined) source.prepare(originalWindow, identity)
        path = [...path, index]
        Qt.callLater(focusRow, 0)
    }
    function back() {
        if (!depth) return
        const child = path[path.length - 1]
        path = path.slice(0, -1)
        Qt.callLater(focusRow, child)
    }
    onAboutToShow: {
        originalWindow = source.window
        originalTopology = source.topology
        path = []
    }
    onOpened: {
        source.prepare(originalWindow, 0)
        focusRow(0)
    }
    Connections {
        target: menu.source
        function onChanged() {
            if (menu.visible && (menu.originalWindow !== menu.source.window
                    || menu.originalTopology !== menu.source.topology || !menu.source.entries.length))
                menu.close()
        }
    }
    background: Rectangle {
        radius: theme.tokens.radius.panel
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
    }
    contentItem: ColumnLayout {
        spacing: theme.tokens.space.xs
        RowLayout {
            visible: menu.depth > 0
            Layout.preferredHeight: 32
            ToolButton {
                text: "‹"
                Accessible.name: qsTr("Back to parent menu")
                onClicked: menu.back()
            }
            Label {
                Layout.fillWidth: true
                text: menu.page.title
                textFormat: Text.PlainText
                elide: Text.ElideRight
                font.bold: true
                Accessible.role: Accessible.Heading
            }
        }
        ListView {
            id: list
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            // Each page has distinct accessible rows. Action state updates
            // preserve the page's delegates and keyboard focus.
            model: {
                const pagePath = menu.path.join("/")
                return Array.from({length: menu.rowCount}, (_, index) => pagePath + ":" + index)
            }
            keyNavigationEnabled: true
            Accessible.name: menu.depth ? menu.page.title : qsTr("Application actions")
            Accessible.role: Accessible.List
            Keys.onLeftPressed: event => {
                if (menu.depth && !event.isAutoRepeat) menu.back()
            }
            delegate: ItemDelegate {
                id: row
                required property int index
                readonly property var entry: menu.page.rows[index] ?? {}
                readonly property bool submenu: entry.kind === "submenu"
                readonly property bool heading: entry.kind === "heading"
                readonly property bool radio: entry.indicator === "radio"
                readonly property bool hasIndicator: radio || entry.indicator === "check"
                width: ListView.view.width
                height: 32
                text: entry.label ?? ""
                enabled: submenu || entry.enabled === true
                checked: entry.checked === true
                highlighted: ListView.isCurrentItem && !heading
                Accessible.name: submenu ? qsTr("%1, submenu").arg(text) : text
                Accessible.role: {
                    if (heading) return Accessible.Heading
                    if (radio) return Accessible.RadioButton
                    return hasIndicator ? Accessible.CheckBox : Accessible.MenuItem
                }
                Accessible.focusable: !heading
                Accessible.checkable: hasIndicator
                property string opening: ""
                property string revision: ""
                property int activationKey: 0
                function cancel() {
                    opening = ""
                    activationKey = 0
                }
                function arm() {
                    opening = menu.bridge.captureInput() ? menu.bridge.windowMenuOpening(menu) : ""
                    revision = menu.source.generation
                }
                function submit() {
                    if (!enabled || !menu.bridge.windowMenuFocused(menu)) return
                    if (submenu) menu.openSubmenu(index)
                    else if (menu.source.activate(menu.originalWindow, menu.source.generation, entry.action))
                        menu.close()
                }
                function finish() {
                    const original = opening
                    cancel()
                    if (original.length && original === menu.bridge.windowMenuOpening(menu)
                            && revision === menu.source.generation)
                        submit()
                }
                contentItem: RowLayout {
                    Label {
                        visible: row.hasIndicator
                        Layout.preferredWidth: 16
                        horizontalAlignment: Text.AlignHCenter
                        text: row.radio ? (row.checked ? "●" : "○") : (row.checked ? "✓" : "□")
                        Accessible.ignored: true
                    }
                    Label {
                        Layout.fillWidth: true
                        text: row.text
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.bold: row.heading
                        Accessible.ignored: true
                    }
                    Label {
                        visible: row.submenu
                        text: "›"
                        Accessible.ignored: true
                    }
                }
                onPressed: arm()
                onCanceled: cancel()
                onClicked: finish()
                onEntryChanged: cancel()
                onActiveFocusChanged: if (!activeFocus) cancel()
                Keys.onPressed: function(event) {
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
            ScrollBar.vertical: ScrollBar {}
        }
    }
}
