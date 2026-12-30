import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    component AssistantButton: Luma.ActionButton { appearance: theme }
    title: qsTr("Context Assistant")
    width: 752
    height: 520
    minimumWidth: 280
    minimumHeight: 132
    readonly property bool compact: width < 600
    readonly property bool shortWindow: height < 180
    property int compactSection: 0
    visible: true
    color: "transparent"
    font: theme.uiFont
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        canFullscreen: false
        caption: root.compact ? qsTr("Assistant") : root.title
    }
    onClosing: assistant.close()
    onActiveFocusItemChanged: {
        if (compact) return
        for (let item = activeFocusItem; item; item = item.parent) {
            if (item === sourcesPane) { compactSection = 0; return }
            if (item === searchPane) { compactSection = 1; return }
        }
    }

    Dialogs.FileDialog {
        id: choose
        title: qsTr("Choose a Context File")
        parentWindow: root
        currentFolder: assistant.home
        nameFilters: [qsTr("Text files (*.txt *.md)")]
        onAccepted: assistant.importFile(selectedFile)
    }

    Dialog {
        id: pasteDialog
        title: qsTr("Add Pasted Text")
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(root.width - 38, 530)
        height: Math.min(root.height - 28, 270)
        onOpened: pasteInput.forceActiveFocus()
        onClosed: pasteInput.clear()
        contentItem: ScrollView {
            TextArea {
                id: pasteInput
                placeholderText: qsTr("Paste or type the source text")
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.Wrap
                Accessible.name: qsTr("Source text")
            }
        }
        footer: DialogButtonBox {
            AssistantButton {
                primary: true
                text: qsTr("Add Source")
                enabled: !!pasteInput.text.trim()
                DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole
                onClicked: {
                    assistant.addPasted(pasteInput.text)
                    pasteDialog.close()
                }
            }
            AssistantButton {
                text: qsTr("Cancel")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
                onClicked: pasteDialog.close()
            }
        }
    }

    TabBar {
        id: compactTabs
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        visible: root.compact
        height: root.shortWindow ? 26 : implicitHeight
        currentIndex: root.compactSection
        onCurrentIndexChanged: if (visible && currentIndex >= 0) root.compactSection = currentIndex
        TabButton { text: qsTr("Sources") }
        TabButton { text: qsTr("Search") }
    }

    RowLayout {
        anchors.fill: parent
        anchors.topMargin: compactTabs.visible ? compactTabs.height : 0
        spacing: 0

        Rectangle {
            id: sourcesPane
            visible: !root.compact || root.compactSection === 0
            Layout.preferredWidth: 235
            Layout.fillWidth: root.compact
            Layout.fillHeight: true
            color: theme.tokens.colors.sidebar
            ColumnLayout {
                anchors.fill: parent
                anchors.margins: root.compact ? 6 : theme.tokens.space.section
                spacing: root.compact ? 4 : theme.tokens.space.section
                Label {
                    visible: !root.compact
                    text: qsTr("Sources")
                    font.bold: true
                    font.pixelSize: theme.tokens.font.title
                }
                Flow {
                    visible: !root.compact
                    Layout.fillWidth: true
                    spacing: theme.tokens.space.xs
                    AssistantButton { text: qsTr("Add File…"); enabled: assistant.canAdd; onClicked: choose.open() }
                    AssistantButton { text: qsTr("Paste Text…"); enabled: assistant.canAdd; onClicked: pasteDialog.open() }
                    AssistantButton {
                        text: qsTr("Add Screen…")
                        visible: assistant.captureAvailable
                        enabled: assistant.canCapture
                        onClicked: assistant.capture(false)
                    }
                    AssistantButton {
                        text: qsTr("Add Window…")
                        visible: assistant.captureAvailable
                        enabled: assistant.canCapture
                        onClicked: assistant.capture(true)
                    }
                }
                AssistantButton {
                    id: addSourceButton
                    visible: root.compact
                    Layout.preferredHeight: root.compact ? 26 : implicitHeight
                    text: qsTr("Add Source…")
                    enabled: assistant.canAdd || assistant.canCapture
                    onClicked: addSourceMenu.open()
                    Menu {
                        id: addSourceMenu
                        y: addSourceButton.height
                        MenuItem { text: qsTr("Add File…"); enabled: assistant.canAdd; onTriggered: choose.open() }
                        MenuItem { text: qsTr("Paste Text…"); enabled: assistant.canAdd; onTriggered: pasteDialog.open() }
                        MenuItem {
                            text: qsTr("Add Screen…")
                            visible: assistant.captureAvailable
                            enabled: assistant.canCapture
                            onTriggered: assistant.capture(false)
                        }
                        MenuItem {
                            text: qsTr("Add Window…")
                            visible: assistant.captureAvailable
                            enabled: assistant.canCapture
                            onTriggered: assistant.capture(true)
                        }
                    }
                }
                ScrollView {
                    id: sourceView
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    contentWidth: availableWidth
                    clip: true
                    ColumnLayout {
                        width: sourceView.availableWidth
                        spacing: theme.tokens.space.section
                        Label {
                            Layout.fillWidth: true
                            visible: root.compact && text.length > 0
                            text: qsTr(assistant.message)
                            textFormat: Text.PlainText
                            wrapMode: Text.WordWrap
                            color: theme.tokens.colors.muted
                        }
                        Repeater {
                            model: assistant.sources.length
                            ColumnLayout {
                                id: item
                                required property int index
                                readonly property var source: assistant.sources[index]
                                Layout.fillWidth: true
                                spacing: 0
                                Label {
                                    Layout.fillWidth: true
                                    text: item.source ? item.source.label : ""
                                    textFormat: Text.PlainText
                                    font.bold: true
                                    elide: Text.ElideRight
                                }
                                Label {
                                    Layout.fillWidth: true
                                    text: item.source ? qsTr(item.source.kind) : ""
                                    color: theme.tokens.colors.muted
                                }
                                RowLayout {
                                    CheckBox {
                                        text: qsTr("Include")
                                        Accessible.name: qsTr("Include %1").arg(item.source ? item.source.label : "")
                                        checked: !!(item.source && item.source.included)
                                        nextCheckState: function() {
                                            if (item.source) assistant.include(item.source.id, !checked)
                                            return item.source && item.source.included ? Qt.Checked : Qt.Unchecked
                                        }
                                    }
                                    AssistantButton {
                                        text: qsTr("Remove")
                                        Accessible.name: qsTr("Remove %1").arg(item.source ? item.source.label : "")
                                        onClicked: { if (item.source) assistant.remove(item.source.id) }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        ColumnLayout {
            id: searchPane
            visible: !root.compact || root.compactSection === 1
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.margins: root.compact ? 6 : theme.tokens.space.page
            spacing: root.compact ? 4 : theme.tokens.space.section
            Label {
                visible: !root.compact
                Layout.fillWidth: true
                text: qsTr("Find in your sources")
                font.bold: true
                font.pixelSize: theme.tokens.font.page
            }
            RowLayout {
                Layout.fillWidth: true
                TextField {
                    id: question
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    placeholderText: qsTr("Ask a question or enter keywords")
                    Accessible.name: qsTr("Question")
                    maximumLength: 240
                    onTextEdited: assistant.invalidateAnswer()
                    onAccepted: assistant.ask(text)
                }
                AssistantButton {
                    primary: true
                    text: root.compact ? qsTr("Find") : qsTr("Find Passages")
                    Accessible.name: qsTr("Find Passages")
                    enabled: !!question.text.trim() && !reader.waiting
                    onClicked: assistant.ask(question.text)
                }
                AssistantButton {
                    text: root.compact ? qsTr("Plan") : qsTr("Send Plan")
                    Accessible.name: qsTr("Send plan to Launcher")
                    enabled: !!question.text.trim() && !reader.waiting
                    onClicked: assistant.sendPlan(question.text)
                }
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: qsTr(assistant.message) || (assistant.sources.length ? "" : qsTr("Add a source to find matching passages offline."))
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.muted
                Accessible.role: Accessible.StaticText
            }
            ScrollView {
                id: results
                Layout.fillWidth: true
                Layout.fillHeight: true
                contentWidth: availableWidth
                clip: true
                ColumnLayout {
                    width: results.availableWidth
                    spacing: theme.tokens.space.md
                    Repeater {
                        model: assistant.results
                        Pane {
                            id: passage
                            required property var modelData
                            Layout.fillWidth: true
                            padding: root.compact ? 6 : theme.tokens.space.md
                            background: Rectangle {
                                radius: theme.tokens.radius.medium
                                color: theme.tokens.colors.surface
                                border.color: theme.tokens.colors.border
                            }
                            ColumnLayout {
                                anchors.fill: parent
                                Label {
                                    Layout.fillWidth: true
                                    text: passage.modelData.source
                                    textFormat: Text.PlainText
                                    font.bold: true
                                    elide: Text.ElideRight
                                }
                                TextArea {
                                    Layout.fillWidth: true
                                    text: passage.modelData.text
                                    textFormat: TextEdit.PlainText
                                    readOnly: true
                                    selectByMouse: true
                                    wrapMode: TextEdit.Wrap
                                    padding: 0
                                    background: null
                                    Accessible.name: qsTr("Passage from %1").arg(passage.modelData.source)
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
