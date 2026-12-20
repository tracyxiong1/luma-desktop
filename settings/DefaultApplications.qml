import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var focusControls: [search, typeList, applicationChoice, saveButton, reloadButton, clearButton]
    property alias typeSearch: search
    readonly property bool feedbackActive: visible && settingsWindow.active && !search.inputMethodComposing
                                          && (search.activeFocus || typeList.activeFocus)
    property string searchSummary: ""
    property int lastResultGeneration: -1
    property int resultReadyGeneration: -1
    property bool resultRevealPending: false
    property bool resultFramePending: false
    function revealResult() {
        if (visible && preferences.showResult && lastResultGeneration !== preferences.generation) {
            lastResultGeneration = preferences.generation
            resultRevealPending = true
        }
    }
    function finishResultReveal() {
        if (!visible) return
        if (resultFramePending) {
            resultFramePending = false
            resultReadyGeneration = lastResultGeneration
        }
        if (resultRevealPending) {
            resultRevealPending = false
            const before = contentItem.contentY
            settingsWindow.revealControl(resultArea)
            if (Math.abs(before - contentItem.contentY) > 0.5) resultFramePending = true
            else resultReadyGeneration = lastResultGeneration
        }
    }
    onVisibleChanged: revealResult()
    onFeedbackActiveChanged: {
        if (!feedbackActive) searchFeedback.stop()
        else if (search.activeFocus) scheduleSearchSummary()
    }
    Connections { target: preferences; function onChanged() { root.revealResult() } }
    function typeName(entry) {
        return entry.grouped ? entry.label : qsTr("%1, %2").arg(entry.label).arg(entry.mime_type)
    }
    function scheduleSearchSummary() {
        searchFeedback.stop()
        if (feedbackActive && preferences.query.length > 0)
            searchFeedback.start()
    }

    Timer {
        id: searchFeedback
        // Let the screen reader finish the key echoes queued during a page switch.
        interval: 1200
        onTriggered: {
            if (!root.feedbackActive) return
            const count = typeList.count
            if (count > 0) {
                root.searchSummary = count === 1 ? qsTr("1 matching type.")
                                                 : qsTr("%1 matching types.").arg(count)
            } else if (preferences.catalogReady) {
                root.searchSummary = noMatches.text
            }
        }
    }
    contentWidth: availableWidth
    clip: true
    function diagnostics() {
        return {search: settingsWindow.box(search), list: settingsWindow.box(typeList),
            application: settingsWindow.box(applicationChoice), save: settingsWindow.box(saveButton),
            reload: settingsWindow.box(reloadButton), clear_override: settingsWindow.box(clearButton),
            application_popup: applicationChoice.popup.visible,
            type_index: typeList.currentIndex, application_index: applicationChoice.currentIndex,
            type_content_y: typeList.contentY, type_count: typeList.count,
            application_text: applicationChoice.contentItem.text, application_text_format: applicationChoice.contentItem.textFormat,
            result: settingsWindow.box(resultArea), message: settingsWindow.box(resultMessage),
            message_text: resultMessage.text, message_visible: resultMessage.visible, result_generation: resultReadyGeneration}
    }
    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.panel
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: "Default Applications"; textFormat: Text.PlainText
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page; font.bold: true
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            text: "Choose which applications open files and links."
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        TextField {
            id: search
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            enabled: !preferences.closing
            placeholderText: "Search types, such as PDF or web links"
            Accessible.name: "Search default application types"
            Accessible.description: root.searchSummary
            text: preferences.query
            onTextEdited: preferences.setQuery(text)
            Keys.onDownPressed: event => {
                event.accepted = !inputMethodComposing && typeList.enabled && typeList.count > 0
                if (event.accepted) {
                    typeList.forceActiveFocus(Qt.TabFocusReason)
                    typeList.choose(0)
                }
            }
            AccessibleSearchStatus {
                id: speechStatus
                anchors.fill: parent
                active: root.feedbackActive
            }
        }
        Rectangle {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            Layout.preferredHeight: Math.min(168, Math.max(48, typeList.count * 48 + 4))
            color: theme.tokens.colors.panel
            radius: theme.tokens.radius.medium
            border.color: typeList.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
            border.width: typeList.activeFocus ? 2 : 1
            ListView {
                id: typeList
                anchors { fill: parent; margins: 2 }
                clip: true
                model: preferences.types
                onModelChanged: {
                    speechStatus.reset()
                    root.searchSummary = ""
                    root.scheduleSearchSummary()
                }
                activeFocusOnTab: true
                enabled: !preferences.saving && !preferences.closing
                Accessible.name: "File and link types"
                Accessible.role: Accessible.List
                currentIndex: -1
                function choose(index) {
                    if (!enabled || index < 0 || index >= count) return
                    currentIndex = index
                    positionViewAtIndex(index, ListView.Contain)
                    const entry = model[index]
                    preferences.selectMime(entry.mime_type)
                    speechStatus.announce(qsTr("%1. %2 of %3")
                        .arg(root.typeName(entry)).arg(index + 1).arg(count))
                }
                Keys.onDownPressed: event => { choose(Math.min(count - 1, currentIndex + 1)); event.accepted = true }
                Keys.onUpPressed: event => { choose(Math.max(0, currentIndex - 1)); event.accepted = true }
                Keys.onPressed: event => {
                    if (event.key === Qt.Key_Home) { choose(0); event.accepted = true }
                    else if (event.key === Qt.Key_End) { choose(count - 1); event.accepted = true }
                    else event.accepted = false
                }
                Keys.onReturnPressed: event => { choose(currentIndex); event.accepted = true }
                Keys.onEnterPressed: event => { choose(currentIndex); event.accepted = true }
                delegate: ItemDelegate {
                    required property var modelData
                    required property int index
                    width: typeList.width
                    height: 48
                    activeFocusOnTab: false
                    highlighted: modelData.mime_type === preferences.mimeType
                    Accessible.name: root.typeName(modelData)
                    Accessible.role: Accessible.ListItem
                    Accessible.selected: highlighted
                    Accessible.onPressAction: if (settingsWindow.active) activate(Qt.OtherFocusReason)
                    contentItem: Column {
                        Text { width: parent.width; text: modelData.label; textFormat: Text.PlainText; elide: Text.ElideRight; color: theme.tokens.colors.text; font: theme.uiFont }
                        Text { width: parent.width; visible: !modelData.grouped; text: modelData.mime_type; textFormat: Text.PlainText; elide: Text.ElideRight; color: theme.tokens.colors.muted; font: theme.uiFont }
                    }
                    background: Rectangle { color: highlighted ? theme.tokens.colors.selection : theme.tokens.colors.transparent; radius: theme.tokens.radius.small }
                    onClicked: activate(Qt.MouseFocusReason)

                    function activate(reason) {
                        if (!enabled || !root.visible) return
                        typeList.forceActiveFocus(reason)
                        typeList.choose(index)
                    }
                }
                ScrollBar.vertical: ScrollBar { }
            }
        }
        Label {
            id: noMatches
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            visible: typeList.count === 0 && !preferences.busy
            text: preferences.query.length ? qsTr("No matching types.") : qsTr("No types are available.")
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            text: !preferences.typeLabel.length ? "Choose a file or link type."
                : preferences.mimeTypes.length === 1 ? preferences.typeLabel + " · " + preferences.mimeType
                : preferences.typeLabel
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            font.bold: true
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            visible: preferences.mimeType.length > 0 && !preferences.busy
            text: "Current default: " + preferences.defaultName
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        ComboBox {
            id: applicationChoice
            property bool pointerNavigation: true
            property point lastPointer: Qt.point(-1, -1)
            property point pointerAnchor

            function awaitPointerMotion() {
                pointerAnchor = lastPointer
                pointerNavigation = false
            }

            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            model: preferences.handlers
            textRole: "name"
            currentIndex: preferences.applicationIndex
            enabled: !preferences.busy && !preferences.closing && count > 0
            Accessible.name: "Application for " + (preferences.mimeTypes.length === 1 ? preferences.mimeType : preferences.typeLabel)
            Connections {
                target: applicationChoice.popup
                function onAboutToShow() { applicationChoice.awaitPointerMotion() }
            }
            Keys.onPressed: event => {
                if (popup.visible && [Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End].includes(event.key))
                    awaitPointerMotion()
                event.accepted = false
            }
            HoverHandler {
                parent: settingsWindow.contentItem
                onPointChanged: {
                    if (hovered && !applicationChoice.popup.visible)
                        applicationChoice.lastPointer = point.scenePosition
                }
            }
            HoverHandler {
                parent: applicationChoice.popup.contentItem
                enabled: applicationChoice.popup.visible
                onPointChanged: {
                    if (!hovered) return
                    const position = point.scenePosition
                    applicationChoice.lastPointer = position
                    const anchor = applicationChoice.pointerAnchor
                    // A popup can appear under a stationary cursor after the keyboard selects a row.
                    if (position.x !== anchor.x || position.y !== anchor.y)
                        applicationChoice.pointerNavigation = true
                }
            }
            contentItem: Text {
                text: applicationChoice.displayText; textFormat: Text.PlainText
                color: theme.tokens.colors.text; font: theme.uiFont; elide: Text.ElideRight
                verticalAlignment: Text.AlignVCenter
                leftPadding: applicationChoice.leftPadding; rightPadding: applicationChoice.indicator.width + applicationChoice.spacing
            }
            delegate: ItemDelegate {
                required property var modelData
                required property int index
                width: applicationChoice.width
                hoverEnabled: applicationChoice.pointerNavigation
                highlighted: applicationChoice.highlightedIndex === index
                contentItem: Text {
                    text: modelData.name
                    textFormat: Text.PlainText
                    color: parent.highlighted && !parent.down ? parent.palette.highlightedText : parent.palette.text
                    font: theme.uiFont
                    elide: Text.ElideRight
                }
                Accessible.name: modelData.name
            }
            onActivated: index => preferences.selectApplication(index)
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            visible: preferences.mimeType.length > 0 && !preferences.busy && applicationChoice.count === 0
            text: "No available application can open this file type."
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        ColumnLayout {
            id: resultArea
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            spacing: theme.tokens.space.section
            Label {
                id: resultMessage
                Layout.fillWidth: true
                visible: preferences.message.length > 0
                text: preferences.message; textFormat: Text.PlainText; wrapMode: Text.WordWrap
                color: preferences.error ? theme.tokens.colors.error : theme.tokens.colors.muted
                Accessible.role: preferences.error ? Accessible.AlertMessage : Accessible.StaticText
            }
            RowLayout {
                Layout.fillWidth: true
                Button { id: saveButton; text: "Set as Default"; Accessible.name: "Set selected application as default"; enabled: preferences.canSave; onClicked: preferences.save() }
                Button { id: reloadButton; text: "Reload"; Accessible.name: "Reload default applications"; enabled: !preferences.busy && !preferences.closing; onClicked: preferences.reload() }
                Item { Layout.fillWidth: true }
                BusyIndicator { running: preferences.busy; visible: running; Layout.preferredWidth: 24; Layout.preferredHeight: 24 }
            }
            Button {
                id: clearButton
                text: "Clear Override"
                Accessible.name: "Clear default application override"
                enabled: preferences.canClearOverride
                onClicked: preferences.clearOverride()
            }
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
