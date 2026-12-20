import Qt.labs.platform as Platform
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

    Shortcut { enabled: root.documentMode; sequences: [StandardKey.Close]; onActivated: root.close() }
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
        onRejected: Qt.callLater(() => editor.forceActiveFocus())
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
    // Qt platform menu shortcuts also register keys across windows. Publish
    // a display-only accelerator and leave handling to the focused editor.
    component NoteMenuItem: Platform.MenuItem {
        required property string label
        required property var keyHint
        text: label + "\t" + (typeof keyHint === "string" ? keyHint : probe.shortcutHint(keyHint))
    }

    // Only managed documents publish actions. The input probe has no document.
    Loader {
        active: root.documentMode
        sourceComponent: Platform.MenuBar {
            window: root
            Platform.Menu {
                title: qsTr("File")
                NoteMenuItem { label: newNote.text; keyHint: StandardKey.New; enabled: newNote.enabled; onTriggered: newNote.trigger() }
                NoteMenuItem { label: createWindow.text; keyHint: "Ctrl+Shift+N"; enabled: createWindow.enabled; onTriggered: createWindow.trigger() }
                NoteMenuItem { label: openNote.text; keyHint: StandardKey.Open; enabled: openNote.enabled; onTriggered: openNote.trigger() }
                Platform.MenuSeparator {}
                NoteMenuItem { label: saveNoteAction.text; keyHint: StandardKey.Save; enabled: saveNoteAction.enabled; onTriggered: saveNoteAction.trigger() }
                NoteMenuItem { label: saveNoteAs.text; keyHint: StandardKey.SaveAs; enabled: saveNoteAs.enabled; onTriggered: saveNoteAs.trigger() }
                Platform.MenuSeparator {}
                NoteMenuItem { label: qsTr("Close Window"); keyHint: StandardKey.Close; onTriggered: root.close() }
            }
            Platform.Menu {
                title: qsTr("Edit")
                NoteMenuItem { label: qsTr("Undo"); keyHint: StandardKey.Undo; enabled: root.canEditDocument && editor.canUndo; onTriggered: editor.undo() }
                NoteMenuItem { label: qsTr("Redo"); keyHint: StandardKey.Redo; enabled: root.canEditDocument && editor.canRedo; onTriggered: editor.redo() }
                Platform.MenuSeparator {}
                NoteMenuItem { label: qsTr("Cut"); keyHint: StandardKey.Cut; enabled: root.canEditDocument && !!editor.selectedText; onTriggered: editor.cut() }
                NoteMenuItem { label: qsTr("Copy"); keyHint: StandardKey.Copy; enabled: !!editor.selectedText; onTriggered: editor.copy() }
                NoteMenuItem { label: qsTr("Paste"); keyHint: StandardKey.Paste; enabled: root.canEditDocument && editor.canPaste; onTriggered: editor.paste() }
                NoteMenuItem { label: qsTr("Select All"); keyHint: StandardKey.SelectAll; enabled: editor.length > 0; onTriggered: editor.selectAll() }
                Platform.MenuSeparator {}
                NoteMenuItem { label: findInNote.text; keyHint: StandardKey.Find; enabled: findInNote.enabled; onTriggered: findInNote.trigger() }
            }
        }
    }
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

    component NoteTool: ToolButton {
        id: tool
        required property string symbol
        width: 32
        height: 30
        hoverEnabled: true
        Accessible.name: text
        Luma.WindowHint {
            appearance: theme
            text: tool.text
            visible: root.active && tool.hovered && !tool.down
        }
        background: Rectangle {
            radius: 15
            color: parent.down ? theme.tokens.colors.selection
                : parent.hovered ? theme.tokens.colors.surface : "transparent"
            border.width: parent.visualFocus ? 2 : theme.highContrast ? 1 : 0
            border.color: parent.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Item {
            Canvas {
                anchors.centerIn: parent
                width: 20; height: 20
                property color ink: enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
                onInkChanged: requestPaint()
                onPaint: {
                    const c = getContext("2d")
                    c.reset()
                    c.strokeStyle = ink
                    c.lineWidth = 1.55
                    c.lineCap = "round"
                    c.lineJoin = "round"
                    c.beginPath()
                    if (symbol === "find") {
                        c.arc(8.5,8.5,5.8,0,2*Math.PI)
                        c.moveTo(13,13); c.lineTo(17.5,17.5)
                    } else if (symbol === "open") {
                        c.roundedRect(2,6,16,11,2,2)
                        c.moveTo(2,9); c.lineTo(2,5); c.quadraticCurveTo(2,3,4,3)
                        c.lineTo(8,3); c.lineTo(11,6)
                    } else if (symbol === "new") {
                        c.moveTo(10,4); c.lineTo(5,4); c.quadraticCurveTo(2,4,2,7)
                        c.lineTo(2,15); c.quadraticCurveTo(2,18,5,18)
                        c.lineTo(13,18); c.quadraticCurveTo(16,18,16,15); c.lineTo(16,10)
                        c.moveTo(7,13); c.lineTo(8,10); c.lineTo(16,2); c.lineTo(18,4)
                        c.lineTo(10,12); c.closePath()
                    } else if (symbol === "window") {
                        c.roundedRect(2,3,16,14,2,2)
                        c.moveTo(2,7); c.lineTo(18,7)
                        c.moveTo(10,10); c.lineTo(10,14); c.moveTo(8,12); c.lineTo(12,12)
                    } else {
                        c.moveTo(10,2); c.lineTo(10,12)
                        c.moveTo(6,8); c.lineTo(10,12); c.lineTo(14,8)
                        c.moveTo(3,11); c.lineTo(3,15); c.quadraticCurveTo(3,17,5,17)
                        c.lineTo(15,17); c.quadraticCurveTo(17,17,17,15); c.lineTo(17,11)
                        if (symbol === "copy") {
                            c.moveTo(16,1); c.lineTo(16,5); c.moveTo(14,3); c.lineTo(18,3)
                        }
                    }
                    c.stroke()
                }
            }
        }
    }

    component ToolGroup: Rectangle {
        default property alias buttons: groupRow.data
        width: groupRow.width + 4
        height: 32
        radius: 16
        readonly property color surface: theme.tokens.colors.surface
        color: Qt.rgba(surface.r, surface.g, surface.b, theme.highContrast ? 1 : 0.56)
        border.width: 1
        border.color: theme.highContrast ? theme.tokens.colors.border : "#35ffffff"
        Row {
            id: groupRow
            anchors.centerIn: parent
        }
    }

    header: Luma.WindowTitleBar {
        id: chrome
        targetWindow: root
        appearance: theme
        documentModified: root.documentMode && noteDocument.dirty
        readonly property bool integrated: root.documentMode && !root.compact
        displayCaption: integrated ? "" : caption
        dragEnd: integrated ? tools.x - 6 : width - resizeFrame.corner
        Label {
            visible: chrome.integrated
            x: chrome.dragStart + 4
            width: Math.max(0, chrome.dragEnd - x)
            anchors.verticalCenter: parent.verticalCenter
            text: visible ? noteDocument.name : ""
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
            font.pixelSize: theme.tokens.font.body
            font.weight: Font.DemiBold
            color: theme.tokens.colors.text
        }
        Row {
            id: tools
            visible: chrome.integrated
            anchors.right: parent.right
            anchors.rightMargin: 12
            anchors.verticalCenter: parent.verticalCenter
            spacing: 7
            ToolGroup {
                visible: root.canEditDocument
                NoteTool { symbol: "new"; action: newNote }
                NoteTool { symbol: "open"; action: openNote }
                NoteTool { symbol: "save"; action: saveNoteAction }
                NoteTool { id: saveAsNote; symbol: "copy"; action: saveNoteAs }
            }
            ToolGroup {
                visible: notesWindows !== null
                NoteTool { id: newNoteWindow; symbol: "window"; action: createWindow }
            }
            ToolGroup {
                visible: root.canEditDocument
                NoteTool { symbol: "find"; action: findInNote }
            }
        }
    }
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
        anchors.margins: chrome.integrated ? 1 : root.bodyInset
        spacing: root.compact ? theme.tokens.space.sm : theme.tokens.space.xl
        // Keep auxiliary rows clear of the frame while the editor fills the body.
        RowLayout {
            visible: !chrome.integrated && !root.findOpen
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                text: root.documentMode ? noteDocument.name : "A place to think."
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                font.pixelSize: root.compact ? theme.tokens.font.subtitle : theme.tokens.font.hero
                color: theme.tokens.colors.text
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
        Button {
            Layout.leftMargin: theme.tokens.space.md
            id: recoverNoteWindows
            visible: reopenWindows.enabled && !root.compact
            action: reopenWindows
        }
        RowLayout {
            Layout.leftMargin: chrome.integrated ? theme.tokens.space.md : 0
            Layout.rightMargin: chrome.integrated ? theme.tokens.space.md : 0
            visible: root.draftPending && !root.compact
            Button { id: recoverNote; action: recoverDraft }
            Button { action: discardDraft }
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: chrome.integrated ? theme.tokens.space.md : 0
            Layout.rightMargin: chrome.integrated ? theme.tokens.space.md : 0
            visible: text.length > 0
            text: root.documentMode ? [noteDocument.message, notesWindows.message].filter(value => value).join("\n") : ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        RowLayout {
            Layout.leftMargin: chrome.integrated ? theme.tokens.space.md : 0
            Layout.rightMargin: chrome.integrated ? theme.tokens.space.md : 0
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
            Layout.leftMargin: chrome.integrated ? theme.tokens.space.md : 0
            Layout.rightMargin: chrome.integrated ? theme.tokens.space.md : 0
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
                padding: chrome.integrated ? 20 : 6
                background: Rectangle {
                    color: theme.tokens.colors.surface
                    radius: root.visibility === Window.Windowed ? theme.tokens.radius.large : 0
                    topLeftRadius: 0
                    topRightRadius: 0
                }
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
