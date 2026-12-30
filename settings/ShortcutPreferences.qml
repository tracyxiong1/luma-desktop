import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Pane {
    id: root
    required property var settingsWindow
    readonly property var state: shortcutSettings.model
    readonly property alias firstControl: desktop
    readonly property list<Item> focusControls: [desktop, lock, sharing, workspace, application, apply, defaults, reload]
    padding: theme.tokens.space.section

    function diagnostics() {
        return {show_desktop: desktop.diagnostics(), lock_session: lock.diagnostics(),
            stop_sharing: sharing.diagnostics(), workspace_overview: workspace.diagnostics(),
            application_overview: application.diagnostics(), apply: settingsWindow.box(apply),
            defaults: settingsWindow.box(defaults), reload: settingsWindow.box(reload),
            message: status.text, conflict: state.conflict, storage: state.storage,
            draft: state.draft, active: state.active, revision: state.revision}
    }

    component BindingChoice: PreferenceChoice {
        required property string action
        required property string description
        Layout.fillWidth: true
        Accessible.name: description
        Accessible.onPressAction: if (enabled) popup.open()
        enabled: root.state.ready && !root.state.pending && !root.state.stale
        model: root.state.keys
        textRole: "label"
        valueRole: "key"
        currentIndex: savedIndex(root.state.draft[action] || "")
        popup.height: boundedPopupHeight(224, root.settingsWindow.height * 0.55)
        onActivated: shortcutSettings.select(action, currentValue)
        function diagnostics() {
            return Object.assign(root.settingsWindow.box(this), {popup: popup.opened,
                popup_visible: popup.visible, highlight: highlightedIndex,
                option: highlightedOption(root.settingsWindow)})
        }
    }

    background: Rectangle {
        color: theme.tokens.colors.surface
        border.color: theme.tokens.colors.border
        radius: theme.tokens.radius.large
    }

    ColumnLayout {
        width: parent.width
        spacing: theme.tokens.space.md
        Label {
            text: qsTr("Keyboard Shortcuts")
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        GridLayout {
            Layout.fillWidth: true
            columns: width >= 360 ? 2 : 1
            rowSpacing: theme.tokens.space.md
            columnSpacing: theme.tokens.space.md
            Label { text: desktop.description }
            BindingChoice { id: desktop; action: "show_desktop"; description: qsTr("Show Desktop") }
            Label { text: lock.description }
            BindingChoice { id: lock; action: "lock_session"; description: qsTr("Lock Session") }
            Label { text: sharing.description }
            BindingChoice { id: sharing; action: "stop_sharing"; description: qsTr("Stop Screen Sharing") }
            Label { text: workspace.description }
            BindingChoice { id: workspace; action: "workspace_overview"; description: qsTr("Workspace Overview") }
            Label { text: application.description }
            BindingChoice { id: application; action: "application_overview"; description: qsTr("Application Overview") }
        }
        Flow {
            Layout.fillWidth: true
            spacing: theme.tokens.space.md
            PreferenceButton {
                id: apply
                highlighted: true
                text: root.state.storage === "write_failed" ? qsTr("Retry Save") : qsTr("Apply Shortcuts")
                enabled: root.state.can_apply
                onClicked: shortcutSettings.apply(root.settingsWindow)
            }
            PreferenceButton {
                id: defaults
                text: qsTr("Restore Defaults")
                enabled: root.state.can_reset
                onClicked: shortcutSettings.defaults()
            }
            PreferenceButton {
                id: reload
                text: qsTr("Reload")
                visible: root.state.stale
                onClicked: shortcutSettings.reload()
            }
        }
        Label {
            id: status
            Layout.fillWidth: true
            visible: text.length > 0
            readonly property bool conflict: root.state.conflict && !root.state.stale
            text: {
                if (!conflict) return root.state.message
                const choices = [desktop, lock, sharing, workspace, application]
                const messages = []
                for (const key of root.state.keys) {
                    const owners = choices.filter(choice => root.state.draft[choice.action] === key.key)
                    if (owners.length > 1)
                        messages.push(qsTr("%1 share %2. Choose a different key.")
                            .arg(owners.map(choice => choice.description).join(qsTr(" and "))).arg(key.label))
                }
                return messages.join("\n")
            }
            color: conflict ? theme.tokens.colors.error : theme.tokens.colors.muted
            wrapMode: Text.WordWrap
        }
        Label {
            Layout.fillWidth: true
            text: qsTr("Emergency exit ends this session. Hold Ctrl, left Alt and Shift, then press End.")
            color: theme.tokens.colors.muted
            wrapMode: Text.WordWrap
        }
    }
}
