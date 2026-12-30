import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var report: sessionRecovery.report
    readonly property bool ready: report.profile !== undefined
    contentWidth: availableWidth
    clip: true
    activeFocusOnTab: true
    Accessible.name: qsTr("Session recovery results")
    onVisibleChanged: sessionRecovery.activate(visible)
    background: Rectangle {
        color: "transparent"
        border.color: theme.tokens.colors.focus
        border.width: root.activeFocus ? 2 : 0
    }

    function scrollBy(amount) {
        const flick = contentItem
        if (!flick) return
        flick.cancelFlick()
        const maximum = flick.originY + Math.max(0, flick.contentHeight - flick.height)
        flick.contentY = Math.max(flick.originY, Math.min(flick.contentY + amount, maximum))
    }
    Keys.onPressed: event => {
        switch (event.key) {
        case Qt.Key_PageUp: root.scrollBy(-root.availableHeight); break
        case Qt.Key_PageDown: root.scrollBy(root.availableHeight); break
        case Qt.Key_Up: root.scrollBy(-32); break
        case Qt.Key_Down: root.scrollBy(32); break
        default: return
        }
        event.accepted = true
    }

    function statusText(state) {
        switch (state) {
        case "starting": return qsTr("Opening…")
        case "running": return qsTr("Restored")
        case "already_running": return qsTr("Already open")
        case "closed": return qsTr("Closed")
        case "no_window": return qsTr("Waiting for a window…")
        case "failed": return qsTr("Skipped")
        default: return qsTr("Unknown")
        }
    }

    function diagnostics() {
        if (!visible) return {}
        const rows = []
        for (let i = 0; i < sections.count; i++) {
            const section = sections.itemAt(i)
            if (section) rows.push(...section.renderedRows())
        }
        return {notice: notice.text, notice_visible: notice.visible, focused: activeFocus, rows: rows}
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Session Recovery")
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        Label {
            id: notice
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            visible: !root.ready || !root.report.profile
            text: !root.ready ? qsTr("Connecting to session recovery…") : qsTr("This session has no saved profile.")
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
        }
        Repeater {
            id: sections
            model: root.ready && root.report.profile ? [
                { title: qsTr("Applications"), data: root.report.applications, applications: true },
                { title: qsTr("Documents"), data: root.report.documents, applications: false }
            ] : []
            ColumnLayout {
                required property var modelData
                Layout.fillWidth: true
                Layout.leftMargin: theme.tokens.space.page
                Layout.rightMargin: theme.tokens.space.page
                spacing: theme.tokens.space.md
                function renderedRows() {
                    const result = []
                    for (let i = 0; i < attempts.count; i++) {
                        const attempt = attempts.itemAt(i)
                        if (attempt) result.push(attempt.readLabels())
                    }
                    if (sectionNotice.visible)
                        result.push({title: modelData.title, status: "", detail: sectionNotice.text})
                    return result
                }
                Label { text: modelData.title; font.bold: true }
                Label {
                    id: sectionNotice
                    Layout.fillWidth: true
                    visible: !modelData.data.available || attempts.count === 0
                    text: !modelData.data.available ? qsTr("The saved recovery record is unavailable.")
                        : !modelData.data.enabled ? (modelData.applications
                            ? qsTr("This session started without automatic recovery for applications.")
                            : qsTr("This session started without automatic recovery for documents."))
                        : modelData.applications ? qsTr("No saved applications were scheduled to reopen.")
                                                 : qsTr("No saved documents were scheduled to reopen.")
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    color: theme.tokens.colors.muted
                }
                Repeater {
                    id: attempts
                    model: modelData.data.rows
                    ColumnLayout {
                        required property var modelData
                        Layout.fillWidth: true
                        function readLabels() {
                            return {title: itemTitle.text, status: itemStatus.text, detail: itemDetail.text,
                                plain: itemTitle.textFormat === Text.PlainText && itemDetail.textFormat === Text.PlainText}
                        }
                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                id: itemTitle
                                Layout.fillWidth: true
                                text: modelData.title
                                textFormat: Text.PlainText
                                wrapMode: Text.Wrap
                            }
                            Label {
                                id: itemStatus
                                text: root.statusText(modelData.state)
                                color: modelData.state === "failed" ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
                            }
                        }
                        Label {
                            id: itemDetail
                            Layout.fillWidth: true
                            visible: text !== ""
                            text: modelData.detail
                            textFormat: Text.PlainText
                            wrapMode: Text.WordWrap
                            color: theme.tokens.colors.muted
                        }
                    }
                }
            }
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
