import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ColumnLayout {
    id: page
    required property var controller
    signal back()
    readonly property var history: controller.view
    readonly property bool activationPending: pressedEntry.length > 0
    signal diagnosticsChanged()
    property alias searchField: search
    property alias enableBox: enable
    property alias imagesBox: images
    property alias formattingBox: formatting
    property alias clearButton: clear
    property alias removeButton: remove
    property alias backButton: back
    readonly property alias list: results
    property string pressedEntry: ""
    property int pressedKey: 0
    property bool pendingRowFocus: false
    required property real listHeightLimit
    spacing: theme.tokens.space.sm

    function focusRow(index) {
        cancelCopy()
        if (index < 0 || index >= results.count) return
        results.currentIndex = index
        results.positionViewAtIndex(index, ListView.Contain)
        results.forceLayout()
        results.currentItem?.forceActiveFocus(Qt.TabFocusReason)
    }

    function cancelCopy() {
        pressedEntry = ""
        pressedKey = 0
    }

    function focusPendingRow() {
        if (!pendingRowFocus || history.search_pending) return
        pendingRowFocus = false
        if (visible && search.activeFocus && results.count) focusRow(0)
    }

    function removeSelected(target) {
        const selected = results.currentItem
        if (!visible || !selected || selected.entryId !== target) return
        cancelCopy()
        if (results.count === 1) search.forceActiveFocus(Qt.TabFocusReason)
        controller.remove(selected.entryId)
    }

    function copyKeyPress(event, entry) {
        if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
        if (event.modifiers & ~Qt.KeypadModifier) return
        event.accepted = true
        if (event.isAutoRepeat) return
        pressedEntry = entry
        pressedKey = entry ? event.key : 0
    }

    function copyKeyRelease(event, entry) {
        if (event.key !== pressedKey) return
        event.accepted = true
        if (event.isAutoRepeat) return
        const original = pressedEntry
        cancelCopy()
        if (visible && original && entry === original) controller.copy(original)
    }

    onVisibleChanged: if (!visible) {
        pendingRowFocus = false
        cancelCopy()
    }
    onHistoryChanged: if (pendingRowFocus && !history.search_pending) Qt.callLater(focusPendingRow)
    onActivationPendingChanged: diagnosticsChanged()

    RowLayout {
        Layout.fillWidth: true
        Button {
            id: back
            text: qsTr("Back")
            Accessible.name: qsTr("Back to Control Center")
            onClicked: page.back()
        }
        Label {
            text: qsTr("Clipboard History")
            font.bold: true
            font.pixelSize: theme.tokens.font.subtitle
            color: theme.tokens.colors.text
            Accessible.role: Accessible.Heading
        }
    }
    Label {
        visible: !page.history.loaded || !page.history.available
        Layout.fillWidth: true
        text: page.history.failed ? qsTr("Clipboard history is unavailable.")
            : page.history.loaded ? qsTr("History is only available in local sessions. You can still copy and paste between apps on this desktop.")
            : qsTr("Loading…")
        color: theme.tokens.colors.muted
        wrapMode: Text.WordWrap
    }
    RowLayout {
        visible: page.history.available
        Layout.fillWidth: true
        CheckBox {
            id: enable
            Layout.fillWidth: true
            text: qsTr("Keep copied text")
            checked: page.history.enabled
            nextCheckState: function() { return checkState }
            onClicked: page.controller.configure(!checked)
            Accessible.onPressAction: page.controller.configure(!checked)
        }
        Button {
            id: clear
            text: qsTr("Clear History")
            enabled: page.history.count > 0
            onClicked: page.controller.clear()
            Accessible.onPressAction: if (enabled) page.controller.clear()
        }
    }
    CheckBox {
        id: images
        Layout.fillWidth: true
        visible: page.history.available && page.history.enabled
        text: qsTr("Also keep PNG images")
        checked: page.history.images_enabled === true
        nextCheckState: function() { return checkState }
        onClicked: page.controller.configureImages(!checked)
        Accessible.onPressAction: page.controller.configureImages(!checked)
    }
    CheckBox {
        id: formatting
        Layout.fillWidth: true
        visible: page.history.available && page.history.enabled
        text: qsTr("Also keep HTML and Markdown")
        checked: page.history.formatting_enabled === true
        nextCheckState: function() { return checkState }
        onClicked: page.controller.configureFormatting(!checked)
        Accessible.onPressAction: page.controller.configureFormatting(!checked)
    }
    Label {
        visible: page.history.available
        Layout.fillWidth: true
        text: page.history.images_enabled
              ? qsTr("Keeps up to 32 items for one hour, including 8 PNG images up to 1 MiB each. Locking clears the history.")
              : qsTr("Keeps up to 32 text items for one hour. Locking clears the history.")
        wrapMode: Text.WordWrap
        color: theme.tokens.colors.muted
    }
    TextField {
        id: search
        visible: page.history.available && page.history.enabled
        Layout.fillWidth: true
        placeholderText: page.history.images_enabled ? qsTr("Search clipboard history") : qsTr("Search copied text")
        Accessible.name: placeholderText
        maximumLength: 256
        selectByMouse: true
        onTextChanged: {
            page.pendingRowFocus = false
            page.cancelCopy()
            page.controller.search(text)
        }
        onActiveFocusChanged: if (!activeFocus) {
            page.pendingRowFocus = false
            page.cancelCopy()
        }
        Keys.onPressed: event => {
            Luma.TextCommands.handle(search, event)
            if (event.accepted || search.inputMethodComposing) {
                page.pendingRowFocus = false
                return
            }
            if (event.key === Qt.Key_Down && event.modifiers === Qt.NoModifier
                    && (page.history.search_pending || results.count)) {
                event.accepted = true
                if (page.history.search_pending) page.pendingRowFocus = true
                else page.focusRow(0)
            } else {
                page.pendingRowFocus = false
                page.copyKeyPress(event, page.history.rows[0]?.id ?? "")
            }
        }
        Keys.onReleased: event => page.copyKeyRelease(event, page.history.rows[0]?.id ?? "")
    }
    Label {
        visible: search.visible && !page.history.search_pending && !results.count
        text: page.history.images_enabled
              ? (page.history.count ? qsTr("No matching items") : qsTr("No copied items"))
              : (page.history.count ? qsTr("No matching text") : qsTr("No copied text"))
        color: theme.tokens.colors.muted
    }
    ListView {
        id: results
        Layout.fillWidth: true
        Layout.preferredHeight: visible ? Math.min(count * 34, page.listHeightLimit) : 0
        visible: search.visible && count > 0
        clip: true
        model: page.controller.entries
        Accessible.role: Accessible.List
        Accessible.name: page.history.images_enabled ? qsTr("Clipboard history results") : qsTr("Copied text")
        activeFocusOnTab: visible
        keyNavigationEnabled: false
        ScrollBar.vertical: ScrollBar {}
        onActiveFocusChanged: {
            if (activeFocus && !currentItem?.activeFocus)
                page.focusRow(Math.max(0, currentIndex))
        }

        delegate: ItemDelegate {
            id: entry
            required property var entryInfo
            required property int index
            readonly property string entryId: entryInfo.id
            property string pressedEntry: ""
            width: results.width - 12
            height: 34
            focus: ListView.isCurrentItem
            activeFocusOnTab: false
            highlighted: activeFocus
            text: entryInfo.preview
            Accessible.name: text
            Accessible.description: qsTr("Press Enter to copy or Delete to remove from history.")
            onActiveFocusChanged: if (!activeFocus) page.cancelCopy()
            Keys.onPressed: event => {
                if (event.modifiers === Qt.NoModifier) {
                    switch (event.key) {
                    case Qt.Key_Delete:
                        event.accepted = true
                        if (!event.isAutoRepeat && results.currentItem === entry) page.removeSelected(entryId)
                        return
                    case Qt.Key_Up:
                        if (index === 0) search.forceActiveFocus(Qt.TabFocusReason)
                        else page.focusRow(index - 1)
                        event.accepted = true
                        return
                    case Qt.Key_Down: page.focusRow(index + 1); event.accepted = true; return
                    case Qt.Key_Home: page.focusRow(0); event.accepted = true; return
                    case Qt.Key_End: page.focusRow(results.count - 1); event.accepted = true; return
                    case Qt.Key_PageUp:
                    case Qt.Key_PageDown: {
                        const step = Math.max(1, Math.floor(results.height / entry.height))
                        const direction = event.key === Qt.Key_PageUp ? -1 : 1
                        page.focusRow(Math.max(0, Math.min(results.count - 1, index + direction * step)))
                        event.accepted = true
                        return
                    }
                    }
                }
                page.copyKeyPress(event, entryId)
            }
            Keys.onReleased: event => page.copyKeyRelease(event, entryId)
            onPressed: {
                results.currentIndex = index
                forceActiveFocus(Qt.MouseFocusReason)
                pressedEntry = entryId
            }
            onCanceled: pressedEntry = ""
            onClicked: {
                const original = pressedEntry
                pressedEntry = ""
                if (page.visible && original === entryId) page.controller.copy(original)
            }
            Accessible.onPressAction: if (page.visible) page.controller.copy(entryId)
            contentItem: Label {
                text: entry.text
                textFormat: Text.PlainText
                elide: Text.ElideRight
                verticalAlignment: Text.AlignVCenter
                color: theme.tokens.colors.text
            }
        }
    }
    Button {
        id: remove
        readonly property string target: results.currentItem?.entryId ?? ""
        property string pressTarget: ""
        text: qsTr("Remove Selected")
        visible: results.visible
        enabled: target.length > 0
        Layout.alignment: Qt.AlignRight
        onPressed: pressTarget = target
        onCanceled: pressTarget = ""
        onClicked: {
            const original = pressTarget
            pressTarget = ""
            page.removeSelected(original)
        }
        Accessible.onPressAction: if (enabled) page.removeSelected(target)
    }
    Label {
        Layout.fillWidth: true
        visible: page.history.available && page.history.failed
        text: qsTr("The clipboard history action failed.")
        wrapMode: Text.WordWrap
        color: theme.tokens.colors.errorStrong
        Accessible.role: Accessible.AlertMessage
    }
}
