import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property alias layoutControl: layoutChoice
    readonly property alias shortcutControl: shortcuts.firstControl
    readonly property var focusControls: [layoutChoice, variantChoice, applyNow, save, retry].concat(shortcuts.focusControls)
    readonly property var state: keyboardSettings.model
    onVisibleChanged: if (visible) keyboardSettings.refresh()
    clip: true
    contentWidth: availableWidth

    function diagnostics() {
        return {layout: settingsWindow.box(layoutChoice), variant: settingsWindow.box(variantChoice),
            save: settingsWindow.box(save), apply_now: settingsWindow.box(applyNow),
            retry: settingsWindow.box(retry), active: state.active,
            next: state.next, origin: state.origin, ready: state.ready, busy: state.busy,
            available: state.available, live: state.live, invalid: state.invalid, status: status.text,
            selection: [state.layout, state.variant],
            layout_popup: layoutChoice.popup.opened, layout_highlight: layoutChoice.highlightedIndex,
            variant_popup: variantChoice.popup.opened, variant_highlight: variantChoice.highlightedIndex,
            shortcuts: shortcuts.diagnostics()}
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.panel
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Keyboard")
            visible: settingsWindow.compactNavigation
            font.pixelSize: theme.tokens.font.page
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: root.state.origin === "argument" ? qsTr("Current layout: %1 (launch option)").arg(root.state.active)
                : qsTr("Current layout: %1").arg(root.state.active)
            wrapMode: Text.WordWrap
        }
        Pane {
            visible: root.state.available || root.state.live
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            padding: theme.tokens.space.section
            background: Rectangle {
                color: theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
                radius: theme.tokens.radius.large
            }
            ColumnLayout {
                width: parent.width
                spacing: theme.tokens.space.md
                Label { text: root.state.live ? qsTr("Layout") : qsTr("Layout for the next session") }
                ComboBox {
                    id: layoutChoice
                    Layout.fillWidth: true
                    Accessible.name: root.state.live ? qsTr("Layout") : qsTr("Layout for the next session")
                    model: root.state.layouts
                    textRole: "label"
                    valueRole: "value"
                    currentIndex: indexOfValue(root.state.layout)
                    enabled: root.state.ready && !root.state.busy
                    popup.height: Math.min(popup.implicitHeight, 240, root.settingsWindow.height * 0.6)
                    onActivated: keyboardSettings.selectLayout(currentValue)
                }
                Label { text: qsTr("Variant"); visible: variantChoice.visible }
                ComboBox {
                    id: variantChoice
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Variant")
                    model: root.state.variants
                    textRole: "label"
                    valueRole: "value"
                    currentIndex: indexOfValue(root.state.variant)
                    visible: root.state.variants.length > 1
                    enabled: layoutChoice.enabled
                    popup.height: Math.min(popup.implicitHeight, 240, root.settingsWindow.height * 0.6)
                    onActivated: keyboardSettings.selectVariant(currentValue)
                }
                Flow {
                    Layout.fillWidth: true
                    spacing: theme.tokens.space.md
                    Button {
                        id: applyNow
                        text: root.state.remote ? qsTr("Apply and Reconnect") : qsTr("Apply Now")
                        visible: root.state.live
                        enabled: root.state.can_apply
                        onClicked: keyboardSettings.apply(root.settingsWindow)
                    }
                    Button {
                        id: save
                        text: qsTr("Save for Next Session")
                        visible: root.state.available
                        enabled: root.state.can_save
                        onClicked: {
                            layoutChoice.forceActiveFocus(Qt.TabFocusReason)
                            keyboardSettings.save(root.settingsWindow)
                        }
                    }
                }
            }
        }
        Label {
            id: status
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            visible: text.length > 0
            text: root.state.applying ? (root.state.remote ? qsTr("Applying layout. Reconnect in the browser.")
                                             : qsTr("Applying keyboard layout…"))
                : root.state.saving ? qsTr("Saving keyboard layout…")
                : root.state.status || (root.state.invalid ? qsTr("The saved layout is unavailable. Choose a layout or save Session default.")
                : !root.state.available ? qsTr("Open a saved session profile to set its keyboard layout.") : "")
            color: theme.tokens.colors.muted
            wrapMode: Text.WordWrap
        }
        Button {
            id: retry
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Retry")
            visible: (root.state.available || root.state.live) && !root.state.ready && !root.state.busy
            onClicked: keyboardSettings.refresh()
        }
        ShortcutPreferences {
            id: shortcuts
            settingsWindow: root.settingsWindow
            visible: state.ready
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
        }
        ColumnLayout {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            spacing: theme.tokens.space.sm
            Label {
                text: qsTr("Window Layout Shortcuts")
                font.bold: true
                Accessible.role: Accessible.Heading
            }
            Repeater {
                model: [
                    qsTr("Ctrl+Super+Arrow  Tile the active window"),
                    qsTr("Ctrl+Super+Shift+Arrow  Arrange two windows"),
                    qsTr("Ctrl+Super+C  Center the active window"),
                    qsTr("Ctrl+Super+F  Fill the work area"),
                    qsTr("Ctrl+Super+R  Restore the window")
                ]
                Label {
                    required property string modelData
                    Layout.fillWidth: true
                    text: modelData
                    wrapMode: Text.WordWrap
                }
            }
        }
    }
}
