import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    visible: false
    width: 600
    height: 400
    minimumWidth: 360
    minimumHeight: 240
    title: documentMode && noteDocument.hasFile ? noteDocument.name + " — Luma Notes" : "Luma Notes"
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    readonly property bool documentMode: noteDocument !== null
    readonly property bool draftPending: documentMode && noteDocument.pendingDraft
    readonly property bool canEditDocument: documentMode && !draftPending
    readonly property var outputWorkArea: (screen && noteOutputs.workAreas[screen.name]) || noteOutputs.workArea
    property string discardAction: ""
    property bool approvedClose: false
    property bool applyingEditorView: false
    property int editorViewGeneration: 0

    function fitToOutput() {
        const area = outputWorkArea
        if (!area.width || visibility !== Window.Windowed)
            return
        width = Math.min(width, Math.max(minimumWidth, area.width))
        height = Math.min(height, Math.max(minimumHeight, area.height))
    }

    onOutputWorkAreaChanged: fitToOutput()
    onVisibleChanged: if (visible) fitToOutput()

    function currentEditorView() {
        const flick = noteScroll.contentItem
        const cursor = editor.cursorPosition
        const anchor = cursor === editor.selectionStart ? editor.selectionEnd : editor.selectionStart
        const scrollY = flick ? Math.max(0, flick.contentY - flick.originY) : 0
        return {anchor: anchor, cursor: cursor, scroll_y: scrollY}
    }

    function storeEditorView() {
        if (documentMode && !applyingEditorView) {
            const view = currentEditorView()
            noteDocument.recordView(view.anchor, view.cursor, view.scroll_y)
        }
    }

    function editorViewChanged() {
        if (documentMode && !applyingEditorView)
            Qt.callLater(root.storeEditorView)
    }

    function replaceEditorDocument(text, view, focusEditor) {
        applyingEditorView = true
        const generation = ++editorViewGeneration
        editor.text = text
        Qt.callLater(() => {
            if (generation !== editorViewGeneration)
                return
            // Recover Draft also changes readOnly and removes the focused button.
            if (focusEditor)
                editor.forceActiveFocus()
            const anchor = Math.min(view.anchor ?? 0, editor.length)
            const cursor = Math.min(view.cursor ?? 0, editor.length)
            editor.select(anchor, cursor)
            const flick = noteScroll.contentItem
            if (flick) {
                const limit = Math.max(0, flick.contentHeight - flick.height)
                flick.contentY = flick.originY + Math.min(view.scroll_y ?? 0, limit)
            }
            applyingEditorView = false
        })
    }

    Component.onCompleted: {
        if (documentMode)
            replaceEditorDocument(noteDocument.initialText, noteDocument.initialView, false)
    }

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
        } else if (action === "discard-pending") {
            noteDocument.discardPendingDraft()
        } else if (action === "close" && noteDocument.discardForClose()) {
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
        } else if (notesWindows && !notesWindows.closeWindow(probe)) {
            approvedClose = false
            event.accepted = false
        }
    }

    Shortcut { enabled: root.canEditDocument; sequences: [StandardKey.New]; onActivated: root.requestDocumentAction("new") }
    Shortcut { enabled: root.canEditDocument; sequences: [StandardKey.Open]; onActivated: root.requestDocumentAction("open") }
    Shortcut { enabled: root.canEditDocument; sequences: [StandardKey.Save]; onActivated: root.saveNote() }
    Shortcut { enabled: root.canEditDocument; sequences: [StandardKey.SaveAs]; onActivated: saveDialog.open() }
    Shortcut { enabled: notesWindows ? notesWindows.canOpenWindow : false; sequence: "Ctrl+Shift+N"; onActivated: notesWindows.newWindow() }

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
        onAccepted: {
            noteDocument.save(editor.text, selectedFile)
            Qt.callLater(() => editor.forceActiveFocus())
        }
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
        function onReplaceText(text, view) { root.replaceEditorDocument(text, view, true) }
    }

    function buttonGeometry(button) {
        const point = button.mapToItem(null, 0, 0)
        return {x: point.x, y: point.y, width: button.width, height: button.height}
    }

    header: Luma.WindowTitleBar { id: chrome; targetWindow: root; appearance: theme }
    onFrameSwapped: {
        if (probe.diagnostics) {
            const state = {chrome: chrome.diagnostics(), resizeFrame: chrome.resizeFrame.diagnostics()}
            if (documentMode && discardDialog.visible) {
                const button = discardDialog.standardButton(Dialog.Discard)
                if (button)
                    state.discardNote = buttonGeometry(button)
            }
            if (draftPending)
                state.recoverNote = buttonGeometry(recoverNote)
            if (canEditDocument)
                state.saveAsNote = buttonGeometry(saveAsNote)
            if (notesWindows && notesWindows.canOpenWindow)
                state.newNoteWindow = buttonGeometry(newNoteWindow)
            if (notesWindows && notesWindows.hasOtherWindows)
                state.recoverNoteWindows = buttonGeometry(recoverNoteWindows)
            if (documentMode) {
                state.noteEditor = buttonGeometry(noteScroll)
                state.editorView = currentEditorView()
            }
            probe.recordChrome(state)
        }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: theme.tokens.space.page
        spacing: theme.tokens.space.xl
        RowLayout {
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                text: root.documentMode ? noteDocument.name + (noteDocument.dirty ? " •" : "") : "A place to think."
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                font.pixelSize: theme.tokens.font.hero
                color: theme.tokens.colors.text
            }
            Button {
                id: newNoteWindow
                text: "New Window"
                visible: notesWindows !== null
                enabled: notesWindows ? notesWindows.canOpenWindow : false
                onClicked: notesWindows.newWindow()
            }
        }
        Label { visible: !root.documentMode; text: "Write something, and make it yours."; color: theme.tokens.colors.muted }
        RowLayout {
            visible: root.canEditDocument
            Button { text: "New"; onClicked: root.requestDocumentAction("new") }
            Button { text: "Open…"; onClicked: root.requestDocumentAction("open") }
            Button { text: "Save"; onClicked: root.saveNote() }
            Button { id: saveAsNote; text: "Save As…"; onClicked: saveDialog.open() }
        }
        Button {
            id: recoverNoteWindows
            visible: notesWindows ? notesWindows.hasOtherWindows : false
            text: "Recover Other Windows"
            onClicked: notesWindows.recoverWindows()
        }
        RowLayout {
            visible: root.draftPending
            Button { id: recoverNote; text: "Recover Draft"; onClicked: noteDocument.recoverDraft() }
            Button {
                text: "Discard Draft…"
                onClicked: { root.discardAction = "discard-pending"; discardDialog.open() }
            }
        }
        Label {
            Layout.fillWidth: true
            visible: text.length > 0
            text: root.documentMode ? [noteDocument.message, notesWindows.message].filter(value => value).join("\n") : ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        ScrollView {
            id: noteScroll
            focus: true
            Layout.fillWidth: true
            Layout.fillHeight: true
            Connections {
                target: noteScroll.contentItem
                function onContentYChanged() { root.editorViewChanged() }
            }
            TextArea {
                id: editor
                objectName: "editor"
                focus: true
                readOnly: root.draftPending
                Accessible.name: "Note text"
                placeholderText: "Start writing…"
                font: theme.editorFont
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.Wrap
                persistentSelection: root.documentMode
                onTextChanged: {
                    probe.record(text)
                    root.editorViewChanged()
                }
                onPreeditTextChanged: probe.preedit(preeditText)
                onActiveFocusChanged: probe.focus(activeFocus)
                onCursorPositionChanged: root.editorViewChanged()
                onSelectionStartChanged: {
                    probe.selection(selectionStart, selectionEnd)
                    root.editorViewChanged()
                }
                onSelectionEndChanged: {
                    probe.selection(selectionStart, selectionEnd)
                    root.editorViewChanged()
                }
            }
        }
    }
}
