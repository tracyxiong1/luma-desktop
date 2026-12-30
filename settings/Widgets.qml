import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var details: widgetSettings.draft
    property bool confirmRemoval: false
    contentWidth: availableWidth
    clip: true

    function reviewButtons() {
        const controls = []
        for (let i = 0; i < installed.count; ++i) {
            const row = installed.itemAt(i)
            if (row) controls.push(row.reviewButton)
        }
        return controls
    }

    function focusControls() {
        return [chooseButton, ...reviewButtons(), clock, uptime, enabledCard, save, cancel, remove]
    }

    function diagnostics() {
        const buttons = reviewButtons()
        return {available: widgetSettings.available, choose: settingsWindow.box(chooseButton),
                chooser_visible: chooser.visible, installed: widgetSettings.items,
                reviews: buttons.map(control => settingsWindow.box(control)),
                draft: details.id || "", importing: !!details.importing,
                clock: settingsWindow.box(clock), uptime: settingsWindow.box(uptime),
                checked_clock: clock.checked, checked_uptime: uptime.checked,
                enabled: settingsWindow.box(enabledCard), checked_enabled: enabledCard.checked,
                save: settingsWindow.box(save), cancel: settingsWindow.box(cancel),
                remove: settingsWindow.box(remove), confirm_removal: confirmRemoval,
                message: widgetSettings.message}
    }

    Connections {
        target: widgetSettings
        function onDraftChanged() {
            const data = widgetSettings.draft
            const grants = data.permissions || []
            clock.checked = grants.includes("read_clock")
            uptime.checked = grants.includes("read_uptime")
            enabledCard.checked = !!data.enabled
            root.confirmRemoval = false
            if (data.id) Qt.callLater(function() { enabledCard.forceActiveFocus(Qt.TabFocusReason) })
        }
    }

    Dialogs.FileDialog {
        id: chooser
        title: qsTr("Choose Widget Manifest")
        parentWindow: root.settingsWindow
        currentFolder: widgetSettings.home
        nameFilters: [qsTr("Widget manifests (*.json)")]
        onAccepted: widgetSettings.importManifest(selectedFile)
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Desktop Widgets")
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        Button {
            id: chooseButton
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Import Widget…")
            onClicked: chooser.open()
        }
        Label {
            visible: installed.count === 0 && !root.details.id
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("No installed widgets")
            color: theme.tokens.colors.muted
        }
        Repeater {
            id: installed
            model: widgetSettings.items
            RowLayout {
                required property var modelData
                property alias reviewButton: review
                Layout.fillWidth: true
                Layout.leftMargin: theme.tokens.space.page
                Layout.rightMargin: theme.tokens.space.page
                Label {
                    Layout.fillWidth: true
                    text: modelData.label
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                }
                Label {
                    text: modelData.enabled ? qsTr("Enabled") : qsTr("Disabled")
                    color: theme.tokens.colors.muted
                }
                Button {
                    id: review
                    text: qsTr("Manage")
                    Accessible.name: qsTr("Manage %1").arg(modelData.label)
                    onClicked: widgetSettings.select(modelData.id)
                }
            }
        }
        Pane {
            visible: !!root.details.id
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            padding: theme.tokens.space.section
            background: Rectangle {
                radius: theme.tokens.radius.large
                color: theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
            }
            ColumnLayout {
                anchors.fill: parent
                Label {
                    Layout.fillWidth: true
                    text: root.details.label || ""
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    font.bold: true
                }
                Label {
                    Layout.fillWidth: true
                    text: root.details.program ? root.details.program + " · SHA-256 " + root.details.digest.slice(0, 12) : ""
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: theme.tokens.colors.muted
                }
                CheckBox { id: enabledCard; text: qsTr("Show on desktop") }
                CheckBox {
                    id: clock
                    text: qsTr("Share local time")
                    visible: (root.details.requested || []).includes("read_clock")
                }
                CheckBox {
                    id: uptime
                    text: qsTr("Share system uptime")
                    visible: (root.details.requested || []).includes("read_uptime")
                }
                Flow {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    spacing: theme.tokens.space.control
                    onPositioningComplete: {
                        if (root.visible && (save.activeFocus || cancel.activeFocus || remove.activeFocus))
                            Qt.callLater(root.settingsWindow.revealFocusedControl)
                    }
                    Button {
                        id: save
                        text: root.details.importing ? qsTr("Install") : qsTr("Save Changes")
                        onClicked: widgetSettings.save(clock.checked, uptime.checked, enabledCard.checked)
                    }
                    Button { id: cancel; text: qsTr("Cancel"); onClicked: widgetSettings.cancel() }
                    Button {
                        id: remove
                        visible: !root.details.importing
                        text: root.confirmRemoval ? qsTr("Confirm Remove") : qsTr("Remove…")
                        onClicked: {
                            if (root.confirmRemoval) widgetSettings.remove()
                            else root.confirmRemoval = true
                        }
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            visible: text.length > 0
            text: qsTr(widgetSettings.message)
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
