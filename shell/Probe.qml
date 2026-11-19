import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    visible: true
    width: 600
    height: 400
    minimumWidth: 360
    minimumHeight: 240
    title: "Luma Notes"
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    readonly property bool documentMode: noteDocument !== null
    property string discardAction: ""
    property bool approvedClose: false

    function requestDocumentAction(action) {
        if (noteDocument.dirty) {
            discardAction = action
            discardDialog.open()
        } else {
            runDocumentAction(action)
        }
    }

    function runDocumentAction(action) {
        if (action === "new") {
            noteDocument.newNote()
        } else if (action === "open") {
            openDialog.open()
        } else if (action === "close") {
            approvedClose = true
            root.close()
        }
    }

    function saveNote() {
        if (noteDocument.hasFile)
            noteDocument.save(editor.text)
        else
            saveDialog.open()
    }

    onClosing: event => {
        if (documentMode && noteDocument.dirty && !approvedClose) {
            event.accepted = false
            requestDocumentAction("close")
        }
    }

    Shortcut { enabled: root.documentMode; sequences: [StandardKey.New]; onActivated: root.requestDocumentAction("new") }
    Shortcut { enabled: root.documentMode; sequences: [StandardKey.Open]; onActivated: root.requestDocumentAction("open") }
    Shortcut { enabled: root.documentMode; sequences: [StandardKey.Save]; onActivated: root.saveNote() }
    Shortcut { enabled: root.documentMode; sequences: [StandardKey.SaveAs]; onActivated: saveDialog.open() }

    Dialogs.FileDialog {
        id: openDialog
        title: "Open Note"
        currentFolder: root.documentMode ? noteDocument.folder : ""
        onAccepted: noteDocument.openNote(selectedFile)
    }

    Dialogs.FileDialog {
        id: saveDialog
        title: "Save Note"
        fileMode: Dialogs.FileDialog.SaveFile
        currentFolder: root.documentMode ? noteDocument.folder : ""
        defaultSuffix: "txt"
        onAccepted: noteDocument.save(editor.text, selectedFile)
    }

    Dialog {
        id: discardDialog
        anchors.centerIn: parent
        width: Math.min(parent.width - 32, 320)
        title: "Discard unsaved changes?"
        modal: true
        focus: true
        standardButtons: Dialog.Discard | Dialog.Cancel
        Label {
            width: parent.width
            text: "Changes since the last save will be lost."
            wrapMode: Text.Wrap
        }
        onDiscarded: root.runDocumentAction(root.discardAction)
    }

    Connections {
        target: noteDocument
        function onReplaceText(text) { editor.text = text; editor.forceActiveFocus() }
    }

    header: Luma.WindowTitleBar { id: chrome; targetWindow: root; appearance: theme }
    onFrameSwapped: {
        if (probe.diagnostics)
            probe.recordChrome({chrome: chrome.diagnostics(), resizeFrame: chrome.resizeFrame.diagnostics()})
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: theme.tokens.space.page
        spacing: theme.tokens.space.xl
        Label {
            Layout.fillWidth: true
            text: root.documentMode ? noteDocument.name + (noteDocument.dirty ? " •" : "") : "A place to think."
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
            font.pixelSize: theme.tokens.font.hero
            color: theme.tokens.colors.text
        }
        Label { visible: !root.documentMode; text: "Write something, and make it yours."; color: theme.tokens.colors.muted }
        RowLayout {
            visible: root.documentMode
            Button { text: "New"; onClicked: root.requestDocumentAction("new") }
            Button { text: "Open…"; onClicked: root.requestDocumentAction("open") }
            Button { text: "Save"; onClicked: root.saveNote() }
            Button { text: "Save As…"; onClicked: saveDialog.open() }
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            text: root.documentMode ? noteDocument.message : ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        ScrollView {
            focus: true
            Layout.fillWidth: true
            Layout.fillHeight: true
            TextArea {
                id: editor
                objectName: "editor"
                focus: true
                Accessible.name: "Note text"
                placeholderText: "Start writing…"
                font: theme.editorFont
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.Wrap
                Component.onCompleted: if (root.documentMode) text = noteDocument.initialText
                onTextChanged: probe.record(text)
                onPreeditTextChanged: probe.preedit(preeditText)
                onActiveFocusChanged: probe.focus(activeFocus)
                onSelectionStartChanged: probe.selection(selectionStart, selectionEnd)
                onSelectionEndChanged: probe.selection(selectionStart, selectionEnd)
            }
        }
    }
}
