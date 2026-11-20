import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Context Assistant")
    width: 752
    height: 520
    minimumWidth: 560
    minimumHeight: 330
    visible: !reader.hiddenForCapture
    color: "transparent"
    font: theme.uiFont
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar { targetWindow: root; appearance: theme; canFullscreen: false }
    onClosing: assistant.close()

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
            Button {
                text: qsTr("Add Source")
                enabled: !!pasteInput.text.trim()
                DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole
                onClicked: {
                    assistant.addPasted(pasteInput.text)
                    pasteDialog.close()
                }
            }
            Button {
                text: qsTr("Cancel")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
                onClicked: pasteDialog.close()
            }
        }
    }

    RowLayout {
        anchors.fill: parent
        spacing: 0

        Rectangle {
            Layout.preferredWidth: 235
            Layout.fillHeight: true
            color: theme.tokens.colors.sidebar
            ColumnLayout {
                anchors.fill: parent
                anchors.margins: theme.tokens.space.section
                spacing: theme.tokens.space.section
                Label {
                    text: qsTr("Sources")
                    font.bold: true
                    font.pixelSize: theme.tokens.font.title
                }
                Flow {
                    Layout.fillWidth: true
                    spacing: theme.tokens.space.xs
                    Button { text: qsTr("Add File…"); enabled: assistant.canAdd; onClicked: choose.open() }
                    Button { text: qsTr("Paste Text…"); enabled: assistant.canAdd; onClicked: pasteDialog.open() }
                    Button {
                        text: qsTr("Add Screen…")
                        visible: assistant.captureAvailable
                        enabled: assistant.canCapture
                        onClicked: assistant.capture(false)
                    }
                    Button {
                        text: qsTr("Add Window…")
                        visible: assistant.captureAvailable
                        enabled: assistant.canCapture
                        onClicked: assistant.capture(true)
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
                                    text: item.source ? item.source.kind : ""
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
                                    Button {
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
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.margins: theme.tokens.space.page
            spacing: theme.tokens.space.section
            Label {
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
                    placeholderText: qsTr("Ask a question or enter keywords")
                    Accessible.name: qsTr("Question")
                    maximumLength: 240
                    onTextEdited: assistant.invalidateAnswer()
                    onAccepted: assistant.ask(text)
                }
                Button {
                    text: qsTr("Find Passages")
                    enabled: !!question.text.trim() && !reader.waiting
                    onClicked: assistant.ask(question.text)
                }
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: assistant.message || (assistant.sources.length ? "" : qsTr("Add a source to find matching passages offline."))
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
                            padding: theme.tokens.space.md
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
