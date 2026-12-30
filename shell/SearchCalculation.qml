import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

// Keep calculations separate from the model of launchable applications.
RowLayout {
    id: row
    required property var bridge
    required property var popup
    required property var field
    required property var appearance
    required property var answer
    required property var nextFocus
    property alias copyButton: copy
    readonly property string value: answer?.value || ""
    property string feedback: ""
    onValueChanged: reset()
    onVisibleChanged: if (!visible) reset()
    spacing: appearance.tokens.space.md
    function reset() {
        feedbackTimer.stop()
        feedback = ""
    }
    function copyResult(query) {
        if (!visible || !value || field.composing || query !== field.text) return
        const written = bridge.directory.copyCalculation(popup, copy, query, bridge.captureInput())
        feedback = written ? qsTranslate("Shell", "Result copied") : qsTranslate("Shell", "Could not copy. Try again.")
        feedbackTimer.restart()
    }
    Timer { id: feedbackTimer; interval: 2000; onTriggered: row.reset() }

    Label {
        text: (row.answer?.approximate ? "≈ " : "= ") + row.value
        textFormat: Text.PlainText
        color: row.appearance.tokens.colors.text
        font.pixelSize: 26
        font.weight: Font.DemiBold
        fontSizeMode: Text.HorizontalFit
        minimumPixelSize: row.appearance.tokens.font.small
        elide: Text.ElideRight
        Layout.fillWidth: true
        Accessible.name: qsTranslate("Shell", "Result %1").arg(text)
    }
    Luma.ActionButton {
        id: copy
        appearance: row.appearance
        readonly property string calculationResult: row.value
        property string heldQuery: ""
        text: row.width < 300 ? qsTranslate("Shell", "Copy") : qsTranslate("Shell", "Copy Result")
        Accessible.name: qsTranslate("Shell", "Copy Result")
        horizontalPadding: 12
        verticalPadding: 5
        onPressed: heldQuery = row.field.text
        onCanceled: heldQuery = ""
        onClicked: {
            row.copyResult(heldQuery)
            heldQuery = ""
        }
        Keys.onReturnPressed: event => { if (!event.isAutoRepeat) row.copyResult(row.field.text) }
        Keys.onEnterPressed: event => { if (!event.isAutoRepeat) row.copyResult(row.field.text) }
        Keys.onTabPressed: row.nextFocus.forceActiveFocus(Qt.TabFocusReason)
        Keys.onBacktabPressed: row.field.forceActiveFocus(Qt.BacktabFocusReason)
    }
}
