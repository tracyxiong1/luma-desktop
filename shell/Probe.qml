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
    minimumWidth: 176
    minimumHeight: 152
    title: documentMode && noteDocument.hasFile ? noteDocument.name + " — Luma Notes" : "Luma Notes"
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    readonly property bool documentMode: noteDocument !== null
    readonly property bool draftPending: documentMode && noteDocument.pendingDraft
    readonly property bool canEditDocument: documentMode && !draftPending
    readonly property var outputWorkArea: (screen && noteOutputs.workAreas[screen.name]) || noteOutputs.workArea
    readonly property bool compact: width < 400 || height < 240
    readonly property int bodyInset: compact ? theme.tokens.space.md : theme.tokens.space.page
    property string discardAction: ""
    property bool approvedClose: false
    property bool applyingEditorView: false
    property int editorViewGeneration: 0
    property bool findOpen: false
    property bool findMissing: false
    property var findMatch: null

    function fitToOutput() {
        const area = outputWorkArea
        if (!area.width || visibility !== Window.Windowed)
            return
        width = Math.min(width, Math.max(minimumWidth, area.width))
        height = Math.min(height, Math.max(minimumHeight, area.height))
    }

    onOutputWorkAreaChanged: Qt.callLater(fitToOutput)
    onVisibleChanged: if (visible) fitToOutput()
    onCompactChanged: if (!compact && noteActions) noteActions.close()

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
        if (findOpen) closeFind()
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

    function openFind() {
        findOpen = true
        findQuery.forceActiveFocus(Qt.ShortcutFocusReason)
        findQuery.selectAll()
    }

    function closeFind() {
        findOpen = false
        findQuery.clear()
        editor.forceActiveFocus(Qt.ShortcutFocusReason)
    }

    function stepFind(backwards) {
        if (!findOpen) {
            openFind()
            return
        }
        if (!findQuery.text.length) return
        const selected = findMatch && editor.selectionStart === findMatch.start && editor.selectionEnd === findMatch.end
        const start = backwards || !selected ? editor.selectionStart : editor.selectionEnd
        const result = noteDocument.findText(editor.textDocument, findQuery.text, start, backwards)
        findMissing = result.start === undefined
        findMatch = findMissing ? null : result
        if (findMatch) {
            editor.select(result.start, result.end)
            Qt.callLater(revealFindMatch)
        }
    }

    function revealFindMatch() {
        if (!findOpen || !findMatch || editor.selectionStart !== findMatch.start
                || editor.selectionEnd !== findMatch.end) return
        const flick = noteScroll.contentItem
        const rect = editor.positionToRectangle(findMatch.start)
        const y = editor.y + rect.y
        if (y < flick.contentY || y + rect.height > flick.contentY + flick.height) {
            const bottom = flick.originY + Math.max(0, flick.contentHeight - flick.height)
            const padding = Math.min(theme.tokens.space.sm, Math.max(0, (flick.height - rect.height) / 2))
            const target = y < flick.contentY ? y - padding : y + rect.height + padding - flick.height
            flick.contentY = Math.min(bottom, Math.max(flick.originY, target))
        }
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
    Shortcut { enabled: root.canEditDocument; sequences: [StandardKey.Find]; onActivated: root.openFind() }
    Shortcut { enabled: root.findOpen; sequences: [StandardKey.FindNext]; onActivated: root.stepFind(false) }
    Shortcut { enabled: root.findOpen; sequences: [StandardKey.FindPrevious]; onActivated: root.stepFind(true) }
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
        readonly property real layoutWidth: Math.min(320, root.width - 2 * root.bodyInset)
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: layoutWidth
        title: "Discard unsaved changes?"
        modal: true
        focus: true
        standardButtons: Dialog.Discard | Dialog.Cancel
        contentItem: Item {
            implicitHeight: discardMessage.implicitHeight
            Label {
                id: discardMessage
                width: discardDialog.layoutWidth - discardDialog.leftPadding - discardDialog.rightPadding
                text: "Changes since the last save will be lost."
                wrapMode: Text.WordWrap
            }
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

    Action { id: newNote; text: "New"; enabled: root.canEditDocument; onTriggered: root.requestDocumentAction("new") }
    Action { id: openNote; text: "Open…"; enabled: root.canEditDocument; onTriggered: root.requestDocumentAction("open") }
    Action { id: saveNoteAction; text: "Save"; enabled: root.canEditDocument; onTriggered: root.saveNote() }
    Action { id: saveNoteAs; text: "Save As…"; enabled: root.canEditDocument; onTriggered: saveDialog.open() }
    Action { id: findInNote; text: qsTr("Find…"); enabled: root.canEditDocument; onTriggered: root.openFind() }
    Action {
        id: createWindow
        text: "New Window"
        enabled: notesWindows ? notesWindows.canOpenWindow : false
        onTriggered: notesWindows.newWindow()
    }
    Action {
        id: reopenWindows
        text: "Recover Other Windows"
        enabled: notesWindows ? notesWindows.hasOtherWindows : false
        onTriggered: notesWindows.recoverWindows()
    }
    Action { id: recoverDraft; text: "Recover Draft"; enabled: root.draftPending; onTriggered: noteDocument.recoverDraft() }
    Action {
        id: discardDraft
        text: "Discard Draft…"
        enabled: root.draftPending
        onTriggered: { root.discardAction = "discard-pending"; discardDialog.open() }
    }

    header: Luma.WindowTitleBar { id: chrome; targetWindow: root; appearance: theme }
    onFrameSwapped: {
        if (probe.diagnostics) {
            const state = {chrome: chrome.diagnostics(), resizeFrame: chrome.resizeFrame.diagnostics()}
            if (documentMode && discardDialog.visible) {
                const button = discardDialog.standardButton(Dialog.Discard)
                if (button)
                    state.discardNote = buttonGeometry(button)
                const cancel = discardDialog.standardButton(Dialog.Cancel)
                if (cancel)
                    state.cancelDiscard = buttonGeometry(cancel)
            }
            if (draftPending && !compact)
                state.recoverNote = buttonGeometry(recoverNote)
            if (canEditDocument && !compact)
                state.saveAsNote = buttonGeometry(saveAsNote)
            if (createWindow.enabled && !compact)
                state.newNoteWindow = buttonGeometry(newNoteWindow)
            if (reopenWindows.enabled && !compact)
                state.recoverNoteWindows = buttonGeometry(recoverNoteWindows)
            if (compact && documentMode) {
                state.compactActions = buttonGeometry(actionsButton)
                if (compactFind.visible)
                    state.compactFind = buttonGeometry(compactFind)
                if (noteActions.opened) {
                    state.compactNewWindow = buttonGeometry(menuNewWindow)
                    if (canEditDocument)
                        state.compactSave = buttonGeometry(menuSave)
                }
            }
            if (documentMode) {
                state.noteEditor = buttonGeometry(noteScroll)
                state.editorView = currentEditorView()
                if (findOpen) {
                    const selected = findMatch && editor.selectionStart === findMatch.start
                        && editor.selectionEnd === findMatch.end
                    const rect = selected ? editor.positionToRectangle(findMatch.start) : null
                    const flick = noteScroll.contentItem
                    state.find = {field: buttonGeometry(findQuery), focused: findQuery.activeFocus,
                        missing: findMissing, inView: !!rect &&
                            editor.y + rect.y >= flick.contentY &&
                            editor.y + rect.y + rect.height <= flick.contentY + flick.height}
                }
            }
            probe.recordChrome(state)
        }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.bodyInset
        spacing: root.compact ? theme.tokens.space.sm : theme.tokens.space.xl
        RowLayout {
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                text: root.documentMode ? noteDocument.name + (noteDocument.dirty ? " •" : "") : "A place to think."
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                font.pixelSize: root.compact ? theme.tokens.font.subtitle : theme.tokens.font.hero
                color: theme.tokens.colors.text
            }
            Button {
                id: newNoteWindow
                visible: notesWindows !== null && !root.compact
                action: createWindow
            }
            ToolButton {
                id: compactFind
                visible: root.compact && findInNote.enabled
                text: qsTr("Find")
                Accessible.name: qsTr("Find in note")
                onClicked: root.openFind()
            }
            ToolButton {
                id: actionsButton
                text: "Actions"
                Accessible.name: "Note actions"
                visible: root.documentMode && root.compact
                onClicked: noteActions.open()
                Menu {
                    id: noteActions
                    x: actionsButton.width - width
                    y: actionsButton.height
                    width: Math.min(200, root.width - 2 * root.bodyInset)
                    height: Math.min(implicitHeight, root.height - 2 * root.bodyInset)
                    MenuItem { action: newNote; visible: newNote.enabled; height: visible ? implicitHeight : 0 }
                    MenuItem { action: openNote; visible: openNote.enabled; height: visible ? implicitHeight : 0 }
                    MenuItem {
                        id: menuSave
                        action: saveNoteAction
                        visible: saveNoteAction.enabled
                        height: visible ? implicitHeight : 0
                    }
                    MenuItem { action: saveNoteAs; visible: saveNoteAs.enabled; height: visible ? implicitHeight : 0 }
                    MenuItem { id: menuNewWindow; action: createWindow }
                    MenuItem { action: reopenWindows; visible: reopenWindows.enabled; height: visible ? implicitHeight : 0 }
                    MenuItem { action: recoverDraft; visible: recoverDraft.enabled; height: visible ? implicitHeight : 0 }
                    MenuItem { action: discardDraft; visible: discardDraft.enabled; height: visible ? implicitHeight : 0 }
                }
            }
        }
        Label { visible: !root.documentMode && !root.compact; text: "Write something, and make it yours."; color: theme.tokens.colors.muted }
        RowLayout {
            visible: root.canEditDocument && !root.compact
            Button { action: newNote }
            Button { action: openNote }
            Button { action: saveNoteAction }
            Button { id: saveAsNote; action: saveNoteAs }
            Button { action: findInNote }
        }
        Button {
            id: recoverNoteWindows
            visible: reopenWindows.enabled && !root.compact
            action: reopenWindows
        }
        RowLayout {
            visible: root.draftPending && !root.compact
            Button { id: recoverNote; action: recoverDraft }
            Button { action: discardDraft }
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
        RowLayout {
            visible: root.findOpen
            Layout.fillWidth: true
            spacing: theme.tokens.space.xs
            Keys.onEscapePressed: root.closeFind()
            TextField {
                id: findQuery
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                placeholderText: qsTr("Find in note")
                Accessible.name: placeholderText
                selectByMouse: true
                onTextChanged: {
                    root.findMissing = false
                    root.findMatch = null
                }
                Keys.onPressed: event => {
                    if (inputMethodComposing) return
                    if (event.key === Qt.Key_Escape) root.closeFind()
                    else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
                        root.stepFind((event.modifiers & Qt.ShiftModifier) !== 0)
                    else return
                    event.accepted = true
                }
            }
            ToolButton {
                text: "‹"
                Accessible.name: qsTr("Find previous")
                enabled: findQuery.length > 0
                onClicked: root.stepFind(true)
            }
            ToolButton {
                text: "›"
                Accessible.name: qsTr("Find next")
                enabled: findQuery.length > 0
                onClicked: root.stepFind(false)
            }
            ToolButton {
                text: "×"
                Accessible.name: qsTr("Close find")
                onClicked: root.closeFind()
            }
        }
        Label {
            visible: root.findOpen && root.findMissing
            text: qsTr("No matches")
            color: theme.tokens.colors.muted
            Accessible.role: Accessible.AlertMessage
        }
        ScrollView {
            id: noteScroll
            onHeightChanged: if (root.findMatch) Qt.callLater(root.revealFindMatch)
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
                Keys.onPressed: event => {
                    // AT-SPI can replay the title menu shortcut after returning focus to the editor.
                    if (event.key === Qt.Key_Space && event.modifiers === Qt.AltModifier)
                        event.accepted = true
                    else if (root.findOpen && !editor.inputMethodComposing && event.key === Qt.Key_Escape) {
                        root.closeFind()
                        event.accepted = true
                    }
                }
                onTextChanged: {
                    root.findMatch = null
                    root.findMissing = false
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
