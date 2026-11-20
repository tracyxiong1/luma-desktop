import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ColumnLayout {
    id: page
    required property var controller
    signal back()
    readonly property var history: controller.view
    property alias searchField: search
    property alias enableBox: enable
    property alias clearButton: clear
    property alias backButton: back
    readonly property alias list: results
    spacing: theme.tokens.space.sm

    function copyCurrent() {
        const entry = history.rows[Math.max(0, results.currentIndex)]
        if (entry) controller.copy(entry.id)
    }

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
        text: page.history.loaded ? qsTr("Available in local sessions.")
            : page.history.failed ? qsTr("Clipboard history is unavailable.") : qsTr("Loading…")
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
    Label {
        visible: page.history.available
        Layout.fillWidth: true
        text: qsTr("Keeps up to 32 text items for one hour. Locking clears the history.")
        wrapMode: Text.WordWrap
        color: theme.tokens.colors.muted
    }
    TextField {
        id: search
        visible: page.history.available && page.history.enabled
        Layout.fillWidth: true
        placeholderText: qsTr("Search copied text")
        Accessible.name: placeholderText
        maximumLength: 256
        selectByMouse: true
        onTextChanged: {
            results.currentIndex = 0
            page.controller.search(text)
        }
        Keys.onDownPressed: if (results.count) results.forceActiveFocus(Qt.TabFocusReason)
        onAccepted: page.copyCurrent()
    }
    Label {
        visible: search.visible && !results.count
        text: page.history.count ? qsTr("No matching text") : qsTr("No copied text")
        color: theme.tokens.colors.muted
    }
    ListView {
        id: results
        Layout.fillWidth: true
        Layout.preferredHeight: visible ? Math.min(count * 34, 170) : 0
        visible: search.visible && count > 0
        clip: true
        model: page.history.rows
        reuseItems: true
        activeFocusOnTab: visible
        keyNavigationEnabled: true
        ScrollBar.vertical: ScrollBar {}
        Keys.onReturnPressed: page.copyCurrent()

        delegate: ItemDelegate {
            id: entry
            required property var modelData
            required property int index
            property string pressedEntry: ""
            width: results.width - 12
            height: 34
            highlighted: results.activeFocus && results.currentIndex === index
            text: modelData.preview
            Accessible.name: text
            Accessible.description: qsTr("Copy to clipboard")
            onPressed: pressedEntry = modelData.id
            onCanceled: pressedEntry = ""
            onClicked: {
                const original = pressedEntry
                pressedEntry = ""
                if (original === modelData.id) page.controller.copy(original)
            }
            Accessible.onPressAction: page.controller.copy(modelData.id)
            contentItem: Label {
                text: entry.text
                textFormat: Text.PlainText
                elide: Text.ElideRight
                verticalAlignment: Text.AlignVCenter
                color: theme.tokens.colors.text
            }
        }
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
