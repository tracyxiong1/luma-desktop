import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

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
        spacing: theme.tokens.space.control
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Default Applications"); textFormat: Text.PlainText
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page; font.bold: true
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            text: qsTr("Choose which applications open files and links.")
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        PreferenceSearchField {
            id: search
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            enabled: !preferences.closing
            placeholderText: qsTr("Search types, such as PDF or web links")
            Accessible.name: qsTr("Search default application types")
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
            Layout.preferredHeight: Math.max(1, Math.min(4, typeList.count)) * 44 + 8
            color: theme.tokens.colors.surface
            radius: 11
            border.color: typeList.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
            border.width: typeList.activeFocus ? 2 : 1
            ListView {
                id: typeList
                anchors { fill: parent; margins: 4 }
                clip: true
                model: preferences.types
                onModelChanged: {
                    speechStatus.reset()
                    root.searchSummary = ""
                    root.scheduleSearchSummary()
                }
                activeFocusOnTab: true
                enabled: !preferences.saving && !preferences.closing
                Accessible.name: qsTr("File and link types")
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
                    id: typeRow
                    height: 44
                    activeFocusOnTab: false
                    highlighted: modelData.mime_type === preferences.mimeType
                    Accessible.name: root.typeName(modelData)
                    Accessible.role: Accessible.ListItem
                    Accessible.selected: highlighted
                    Accessible.onPressAction: if (settingsWindow.active) activate(Qt.OtherFocusReason)
                    contentItem: Item {
                        Column {
                            anchors.verticalCenter: parent.verticalCenter
                            x: 6
                            width: parent.width - 18
                            spacing: 1
                            Text {
                                width: parent.width
                                text: typeRow.modelData.label
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                color: theme.tokens.colors.text
                                font: theme.uiFont
                            }
                            Text {
                                width: parent.width
                                visible: !typeRow.modelData.grouped
                                text: typeRow.modelData.mime_type
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                color: theme.tokens.colors.muted
                                font.pixelSize: theme.tokens.font.small
                            }
                        }
                    }
                    background: Rectangle {
                        color: typeRow.highlighted ? theme.tokens.colors.selection
                            : typeRow.hovered && !typeList.moving ? theme.tokens.colors.panel : "transparent"
                        radius: 7
                    }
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
            text: !preferences.typeLabel.length ? qsTr("Choose a file or link type.")
                : preferences.mimeTypes.length === 1 ? preferences.typeLabel + " · " + preferences.mimeType
                : preferences.typeLabel
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            font.bold: true
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            visible: preferences.mimeType.length > 0 && !preferences.busy
            text: qsTr("Current default: %1").arg(preferences.defaultName)
            textFormat: Text.PlainText; wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        PreferenceChoice {
            id: applicationChoice
            Layout.minimumWidth: 0
            Layout.preferredWidth: 1
            Layout.minimumHeight: 30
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
            onActivated: index => preferences.selectApplication(index)
            enabled: !preferences.busy && !preferences.closing && count > 0
            Accessible.name: qsTr("Application for %1").arg(preferences.mimeTypes.length === 1 ? preferences.mimeType : preferences.typeLabel)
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
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
            visible: preferences.mimeType.length > 0 && !preferences.busy && applicationChoice.count === 0
            text: qsTr("No available application can open this file type.")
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
                text: qsTr(preferences.message); textFormat: Text.PlainText; wrapMode: Text.WordWrap
                color: preferences.error ? theme.tokens.colors.error : theme.tokens.colors.muted
                Accessible.role: preferences.error ? Accessible.AlertMessage : Accessible.StaticText
            }
            GridLayout {
                // Measure the available page, not the grid's current column layout.
                readonly property real room: root.availableWidth - 2 * theme.tokens.space.page
                readonly property real pair: Math.max(saveButton.implicitWidth, clearButton.implicitWidth)
                    + reloadButton.implicitWidth + columnSpacing
                columns: room >= saveButton.implicitWidth + reloadButton.implicitWidth
                    + clearButton.implicitWidth + 24 + 3 * columnSpacing ? 4 : room >= pair ? 2 : 1
                columnSpacing: theme.tokens.space.md
                rowSpacing: theme.tokens.space.md
                PreferenceButton {
                    id: saveButton
                    text: qsTr("Set as Default")
                    highlighted: true
                    Accessible.name: qsTr("Set selected application as default")
                    enabled: preferences.canSave
                    onClicked: preferences.save()
                }
                PreferenceButton {
                    id: reloadButton
                    text: qsTr("Reload")
                    Accessible.name: qsTr("Reload default applications")
                    enabled: !preferences.busy && !preferences.closing
                    onClicked: preferences.reload()
                }
                PreferenceButton {
                    id: clearButton
                    text: qsTr("Clear Override")
                    Accessible.name: qsTr("Clear default application override")
                    enabled: preferences.canClearOverride
                    onClicked: preferences.clearOverride()
                }
                Luma.ActivityIndicator {
                    busy: preferences.busy
                    reduceMotion: theme.reduceMotion
                    Layout.preferredWidth: 24
                    Layout.preferredHeight: 24
                }
            }
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
