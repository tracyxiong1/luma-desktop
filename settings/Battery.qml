import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ScrollView {
    id: page
    required property var settingsWindow
    required property var monitor
    readonly property bool watching: visible && settingsWindow.active
    readonly property var supply: monitor.view
    onWatchingChanged: monitor.watch(watching)
    Component.onCompleted: monitor.watch(watching)
    clip: true
    contentWidth: availableWidth

    function diagnostics() {
        return {watching: watching, supply: supply, summary: summary.text,
            source: powerSource.visible ? powerSource.text : "", estimate: estimate.visible ? estimate.text : ""}
    }

    ColumnLayout {
        width: page.availableWidth
        spacing: theme.tokens.space.panel
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Battery")
            visible: settingsWindow.compactNavigation
            font.pixelSize: theme.tokens.font.page
            font.bold: true
            Accessible.role: Accessible.Heading
        }
        Pane {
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
                spacing: theme.tokens.space.panel
                Luma.PowerStatusLabel {
                    id: summary
                    Layout.fillWidth: true
                    supply: page.supply
                    color: supply.warning >= 3 ? theme.tokens.colors.errorStrong : theme.tokens.colors.text
                    font.bold: true
                    font.pixelSize: theme.tokens.font.subtitle
                }
                Label {
                    Layout.fillWidth: true
                    visible: page.settingsWindow.displayState.remote
                        && (page.supply.status === "absent" || page.supply.status === "unavailable")
                    text: qsTr("Check the battery indicator on the device running your browser. This page reports the remote computer’s power status.")
                    wrapMode: Text.WordWrap
                    color: theme.tokens.colors.muted
                }
                ProgressBar {
                    Layout.fillWidth: true
                    visible: page.supply.status === "ready" && page.supply.percentage >= 0
                    from: 0
                    to: 100
                    value: visible ? page.supply.percentage : 0
                    Accessible.ignored: true
                }
                Label {
                    id: powerSource
                    Layout.fillWidth: true
                    visible: text.length > 0
                    text: summary.sourceText
                    wrapMode: Text.WordWrap
                }
                Label {
                    id: estimate
                    Layout.fillWidth: true
                    visible: text.length > 0
                    text: summary.estimateText
                    wrapMode: Text.WordWrap
                    color: theme.tokens.colors.muted
                }
            }
        }
    }
}
