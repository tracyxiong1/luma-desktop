import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var usage: usageTime.model
    readonly property alias trackingControl: track
    readonly property bool narrowRules: availableWidth < 400
    readonly property var focusControls: [track, period, applications, clear, confirm, keepHistory,
                                          reminderMinutes, saveReminder, launchLimitMinutes, saveLaunchLimit,
                                          allowLaunchToday, allowLaunchBriefly, endLaunchException]
    property bool confirming: false
    property string selectedApplication: ""
    readonly property int selectedIndex: usage.rows.findIndex(row => row.id === selectedApplication)
    readonly property var selectedUsage: selectedIndex >= 0 ? usage.rows[selectedIndex] : null
    readonly property int savedReminder: selectedUsage ? selectedUsage.reminderMinutes : 0
    readonly property int savedLaunchLimit: selectedUsage ? selectedUsage.launchLimitMinutes : 0
    contentWidth: availableWidth
    clip: true

    component MinutesInput: SpinBox {
        from: 0
        to: usageTime.maximumReminderMinutes
        editable: true
        readonly property int draft: contentItem.acceptableInput
            ? valueFromText(contentItem.text, locale) : -1
    }

    onVisibleChanged: {
        usageTime.show(visible)
        if (!visible) confirming = false
    }
    function duration(milliseconds) {
        const seconds = Math.floor(milliseconds / 1000)
        const hours = Math.floor(seconds / 3600)
        const minutes = Math.floor(seconds / 60) % 60
        if (hours > 0) return qsTr("%1 h %2 min").arg(hours).arg(minutes)
        if (minutes > 0) return qsTr("%1 min %2 s").arg(minutes).arg(seconds % 60)
        return qsTr("%1 s").arg(seconds)
    }
    function applicationName(entry) {
        return qsTr("%1, %2").arg(entry.name).arg(duration(entry.milliseconds))
    }
    function revealTarget(control) {
        if (!narrowRules) return control
        if ((control === reminderMinutes || control === saveReminder) && reminderFields.height <= height - 8)
            return reminderFields
        if ((control === launchLimitMinutes || control === saveLaunchLimit) && launchLimitFields.height <= height - 8)
            return launchLimitFields
        return control
    }
    function diagnostics() {
        function controlBox(control) {
            return Object.assign(settingsWindow.box(control), {visible: control.visible})
        }
        const row = applications.itemAtIndex(selectedIndex)
        return {track: controlBox(track), period: controlBox(period), periodOpen: period.popup.opened,
                applications: controlBox(applications), listCount: applications.count,
                selectedApplication: selectedApplication, selectedIndex: selectedIndex,
                selectedRow: row ? controlBox(row) : {},
                launchLimitFields: controlBox(launchLimitFields),
                reminderMinutes: controlBox(reminderMinutes), saveReminder: controlBox(saveReminder),
                savedReminder: savedReminder,
                launchLimitMinutes: controlBox(launchLimitMinutes), saveLaunchLimit: controlBox(saveLaunchLimit),
                allowLaunchToday: controlBox(allowLaunchToday), allowLaunchBriefly: controlBox(allowLaunchBriefly),
                endLaunchException: controlBox(endLaunchException),
                savedLaunchLimit: savedLaunchLimit,
                clear: controlBox(clear), confirm: controlBox(confirm),
                tracking: usage.enabled, total: usage.total, days: usage.days,
                ready: usage.ready, confirming: confirming}
    }
    onSelectedIndexChanged: Qt.callLater(applications.restoreSelection)
    onSelectedApplicationChanged: {
        Qt.callLater(resetReminder)
        Qt.callLater(resetLaunchLimit)
    }
    onSavedReminderChanged: Qt.callLater(resetReminder)
    onSavedLaunchLimitChanged: Qt.callLater(resetLaunchLimit)
    function resetReminder() {
        reminderMinutes.value = savedReminder
    }
    function resetLaunchLimit() {
        launchLimitMinutes.value = savedLaunchLimit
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
            text: qsTr("Usage Time")
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        CheckBox {
            id: track
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Record foreground app time")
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
            text: qsTr("Recording pauses after five minutes without input. Daily totals stay in this profile for up to 30 days.")
            color: theme.tokens.colors.muted
            wrapMode: Text.WordWrap
        }
        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            ComboBox {
                id: period
                Accessible.name: qsTr("Usage period")
                model: [qsTr("Today"), qsTr("Last 7 days")]
                currentIndex: root.usage.days === 1 ? 0 : 1
                onActivated: usageTime.setPeriod(currentIndex === 0 ? 1 : 7)
            }
            Label {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignRight
                text: qsTr("Total %1").arg(root.duration(root.usage.total))
                font.bold: true
                color: theme.tokens.colors.text
            }
        }
        Label {
            visible: root.usage.rows.length === 0
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("No recorded usage in this period.")
            color: theme.tokens.colors.muted
        }
        Rectangle {
            visible: applications.count > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Layout.preferredHeight: Math.min(164, Math.max(36, root.height - 16), applications.count * 32 + 4)
            color: theme.tokens.colors.panel
            border.color: applications.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
            border.width: applications.activeFocus ? 2 : 1
            radius: theme.tokens.radius.medium

            ListView {
                id: applications
                anchors { fill: parent; margins: 2 }
                clip: true
                model: usageTime.rows
                currentIndex: -1
                keyNavigationEnabled: false
                activeFocusOnTab: true
                Accessible.name: qsTr("Applications by usage")
                Accessible.role: Accessible.List

                function select(index, speak) {
                    const entry = root.usage.rows[index]
                    if (!entry) return
                    root.selectedApplication = entry.id
                    positionViewAtIndex(index, ListView.Contain)
                    if (speak) usageSpeech.announce(root.applicationName(entry))
                    root.settingsWindow.record()
                }

                function restoreSelection() {
                    if (!activeFocus) return
                    if (count === 0) {
                        period.forceActiveFocus(Qt.OtherFocusReason)
                    } else if (root.selectedIndex < 0) {
                        select(0, true)
                    } else {
                        positionViewAtIndex(root.selectedIndex, ListView.Contain)
                    }
                }

                onActiveFocusChanged: if (activeFocus && count > 0) select(Math.max(0, root.selectedIndex), true)
                Keys.onPressed: event => {
                    if (event.modifiers & (Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))
                        return
                    let index = root.selectedIndex
                    if (event.key === Qt.Key_Home) index = 0
                    else if (event.key === Qt.Key_End) index = count - 1
                    else if (event.key === Qt.Key_Up) index = Math.max(0, index - 1)
                    else if (event.key === Qt.Key_Down) index = Math.min(count - 1, index + 1)
                    else return
                    select(index, index !== root.selectedIndex)
                    event.accepted = true
                }
                delegate: ItemDelegate {
                    required property var usageEntry
                    required property int index
                    width: applications.width
                    height: 32
                    activeFocusOnTab: false
                    focusPolicy: Qt.NoFocus
                    rightPadding: 16
                    highlighted: usageEntry.id === root.selectedApplication
                    Accessible.name: root.applicationName(usageEntry)
                    Accessible.role: Accessible.ListItem
                    Accessible.selected: highlighted
                    Accessible.onPressAction: if (settingsWindow.active) activate(Qt.OtherFocusReason)
                    onClicked: activate(Qt.MouseFocusReason)
                    function activate(reason) {
                        const alreadyFocused = applications.activeFocus
                        applications.select(index, alreadyFocused)
                        applications.forceActiveFocus(reason)
                    }
                    contentItem: RowLayout {
                        Label {
                            Layout.fillWidth: true
                            text: usageEntry.name
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            color: theme.tokens.colors.text
                            Accessible.ignored: true
                        }
                        Label {
                            text: root.duration(usageEntry.milliseconds)
                            color: theme.tokens.colors.text
                            Accessible.ignored: true
                        }
                    }
                    background: Rectangle {
                        color: highlighted ? theme.tokens.colors.selection : theme.tokens.colors.transparent
                        radius: theme.tokens.radius.small
                    }
                }
                ScrollBar.vertical: ScrollBar { }
            }
            AccessibleSearchStatus {
                id: usageSpeech
                active: applications.activeFocus && root.visible && settingsWindow.active
            }
        }
        RowLayout {
            Layout.leftMargin: theme.tokens.space.page
            Button {
                id: clear
                visible: !root.confirming
                enabled: root.usage.usable
                text: qsTr("Clear history…")
                onClicked: { root.confirming = true; keepHistory.forceActiveFocus() }
            }
            Button {
                id: keepHistory
                visible: root.confirming
                text: qsTr("Keep history")
                onClicked: { root.confirming = false; clear.forceActiveFocus() }
            }
            Button {
                id: confirm
                visible: root.confirming
                text: qsTr("Clear all usage")
                onClicked: { usageTime.clearHistory(); root.confirming = false; clear.forceActiveFocus() }
            }
        }
        ColumnLayout {
            visible: root.usage.usable && !!root.selectedUsage && root.selectedUsage.id.endsWith(".desktop")
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Label {
                Layout.fillWidth: true
                text: root.selectedUsage
                    ? qsTr("Daily reminder for %1").arg(root.selectedUsage.name) : ""
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
            }
            GridLayout {
                id: reminderFields
                columns: root.narrowRules ? 2 : 3
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: true
                    Layout.columnSpan: root.narrowRules ? 2 : 1
                    text: qsTr("Minutes (0 to disable)")
                    wrapMode: Text.WordWrap
                    Accessible.ignored: true
                }
                MinutesInput {
                    id: reminderMinutes
                    Accessible.name: qsTr("Daily reminder minutes (0 to disable)")
                }
                Button {
                    id: saveReminder
                    text: qsTr("Save")
                    Accessible.name: qsTr("Save usage reminder")
                    enabled: !!root.selectedUsage && reminderMinutes.draft >= 0
                        && reminderMinutes.draft !== root.savedReminder
                    onClicked: usageTime.setReminder(root.selectedApplication, reminderMinutes.draft)
                }
            }
        }
        ColumnLayout {
            visible: root.usage.usable && !!root.selectedUsage && root.selectedUsage.canLimitLaunches
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Label {
                Layout.fillWidth: true
                text: root.selectedUsage ? qsTr("Daily launch limit for %1").arg(root.selectedUsage.name) : ""
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
            }
            GridLayout {
                id: launchLimitFields
                columns: root.narrowRules ? 2 : 3
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: true
                    Layout.columnSpan: root.narrowRules ? 2 : 1
                    text: qsTr("Minutes (0 to disable)")
                    wrapMode: Text.WordWrap
                    Accessible.ignored: true
                }
                MinutesInput {
                    id: launchLimitMinutes
                    Accessible.name: qsTr("Daily launch limit minutes (0 to disable)")
                }
                Button {
                    id: saveLaunchLimit
                    text: qsTr("Save")
                    Accessible.name: qsTr("Save launch limit")
                    enabled: !!root.selectedUsage && launchLimitMinutes.draft >= 0
                        && launchLimitMinutes.draft !== root.savedLaunchLimit
                    onClicked: usageTime.setLaunchLimit(root.selectedApplication, launchLimitMinutes.draft)
                }
            }
            Button {
                id: allowLaunchToday
                visible: root.selectedUsage?.launchBlocked ?? false
                text: qsTr("Allow launches today")
                onClicked: {
                    usageTime.setLaunchException(root.selectedApplication, true)
                    if (endLaunchException.visible) endLaunchException.forceActiveFocus()
                }
            }
            Button {
                id: allowLaunchBriefly
                visible: root.selectedUsage?.launchBlocked ?? false
                text: qsTr("Allow for 15 minutes")
                onClicked: {
                    usageTime.allowLaunchBriefly(root.selectedApplication)
                    if (endLaunchException.visible) endLaunchException.forceActiveFocus()
                }
            }
            Button {
                id: endLaunchException
                visible: root.selectedUsage?.launchException ?? false
                text: root.selectedUsage?.temporaryLaunch ? qsTr("End 15-minute pass") : qsTr("End today's exception")
                onClicked: {
                    usageTime.setLaunchException(root.selectedApplication, false)
                    if (allowLaunchToday.visible) allowLaunchToday.forceActiveFocus()
                    else if (!visible) launchLimitMinutes.forceActiveFocus()
                }
            }
        }
        Label {
            visible: text.length > 0
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr(root.usage.message)
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        Item { Layout.preferredHeight: theme.tokens.space.page }
    }
}
