import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var usage: usageTime.model
    readonly property var focusControls: [track, period, clear, confirm, keepHistory]
    property bool confirming: false
    contentWidth: availableWidth
    clip: true

    onVisibleChanged: {
        usageTime.show(visible)
        if (!visible) confirming = false
    }
    function duration(milliseconds) {
        const seconds = Math.floor(milliseconds / 1000)
        const hours = Math.floor(seconds / 3600)
        const minutes = Math.floor(seconds / 60) % 60
        if (hours > 0) return hours + " h " + minutes + " min"
        if (minutes > 0) return minutes + " min " + seconds % 60 + " s"
        return seconds + " s"
    }
    function diagnostics() {
        function controlBox(control) {
            return Object.assign(settingsWindow.box(control), {visible: control.visible})
        }
        return {track: controlBox(track), period: controlBox(period), periodOpen: period.popup.opened,
                clear: controlBox(clear), confirm: controlBox(confirm),
                tracking: usage.enabled, total: usage.total, days: usage.days,
                ready: usage.ready, confirming: confirming}
    }
    Connections {
        target: usageTime
        function onChanged() { settingsWindow.record() }
    }
    Connections {
        target: period.popup
        function onOpened() { settingsWindow.record() }
        function onClosed() { settingsWindow.record() }
    }
    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: "Usage Time"
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        CheckBox {
            id: track
            Layout.leftMargin: theme.tokens.space.page
            text: "Record foreground app time"
            checked: root.usage.enabled
            enabled: root.usage.usable && (root.usage.ready || checked)
            nextCheckState: function() {
                usageTime.setEnabled(!checked)
                return usageTime.model.enabled ? Qt.Checked : Qt.Unchecked
            }
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: "Recording pauses after five minutes without input. Daily totals stay in this profile for up to 30 days."
            color: theme.tokens.colors.muted
            wrapMode: Text.WordWrap
        }
        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            ComboBox {
                id: period
                Accessible.name: "Usage period"
                model: ["Today", "Last 7 days"]
                currentIndex: root.usage.days === 1 ? 0 : 1
                onActivated: usageTime.setPeriod(currentIndex === 0 ? 1 : 7)
            }
            Label {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignRight
                text: "Total " + root.duration(root.usage.total)
                font.bold: true
                color: theme.tokens.colors.text
            }
        }
        Label {
            visible: root.usage.rows.length === 0
            Layout.leftMargin: theme.tokens.space.page
            text: "No recorded usage in this period."
            color: theme.tokens.colors.muted
        }
        Repeater {
            model: root.usage.rows
            RowLayout {
                required property var modelData
                Layout.fillWidth: true
                Layout.leftMargin: theme.tokens.space.page
                Layout.rightMargin: theme.tokens.space.page
                Label {
                    Layout.fillWidth: true
                    text: modelData.name
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: theme.tokens.colors.text
                }
                Label {
                    text: root.duration(modelData.milliseconds)
                    color: theme.tokens.colors.text
                }
            }
        }
        RowLayout {
            Layout.leftMargin: theme.tokens.space.page
            Button {
                id: clear
                visible: !root.confirming
                enabled: root.usage.usable
                text: "Clear history…"
                onClicked: { root.confirming = true; keepHistory.forceActiveFocus() }
            }
            Button {
                id: keepHistory
                visible: root.confirming
                text: "Keep history"
                onClicked: { root.confirming = false; clear.forceActiveFocus() }
            }
            Button {
                id: confirm
                visible: root.confirming
                text: "Clear all usage"
                onClicked: { usageTime.clearHistory(); root.confirming = false; clear.forceActiveFocus() }
            }
        }
        Label {
            visible: text.length > 0
            Layout.leftMargin: theme.tokens.space.page
            text: root.usage.message
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        Item { Layout.preferredHeight: theme.tokens.space.page }
    }
}
