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
    title: documentMode && noteDocument.hasFile ? noteDocument.name + " — " + qsTr("Luma Notes") : qsTr("Luma Notes")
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
    property bool closeAfterSave: false
    onActiveChanged: if (active && canEditDocument) noteDocument.checkDisk()
    property bool applyingEditorView: false
    property int editorViewGeneration: 0
    property int zoomSteps: 0
    function zoomTo(steps) {
        zoomSteps = Math.max(-4, Math.min(12, steps))
        if (findMatch) Qt.callLater(revealFindMatch)
    }
    Shortcut { enabled: root.documentMode; sequences: ["Ctrl+=", "Ctrl++"]; onActivated: root.zoomTo(root.zoomSteps + 1) }
    Shortcut { enabled: root.documentMode; sequence: "Ctrl+-"; onActivated: root.zoomTo(root.zoomSteps - 1) }
    Shortcut { enabled: root.documentMode; sequence: "Ctrl+0"; onActivated: root.zoomTo(0) }
    property bool findOpen: false
    readonly property bool canStepFind: canEditDocument && findOpen && findQuery.length > 0
    property bool findMissing: false
    property var findMatch: null
    // A child FileDialog can own focus while its parent still looks active.
    // Update the interaction target even when the parent stops rendering.
    readonly property string noteTarget: !documentMode || !probe.diagnostics || !visible ? ""
        : saveDialog.visible ? "save" : openDialog.visible ? "open"
        : !active ? "" : discardDialog.visible ? "discard" : comparison.visible ? "compare"
        : noteActions.visible || chrome.menuVisible ? "menu"
        : findQuery.activeFocus ? "find" : editor.activeFocus && !editor.readOnly ? "editor" : "other"
    onNoteTargetChanged: if (probe && probe.diagnostics) probe.noteTarget(noteTarget)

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
        } else if (action === "reload") {
            noteDocument.reloadNote()
        } else if (action === "discard-pending") {
            noteDocument.discardPendingDraft()
        } else if (action === "close" && noteDocument.discardForClose()) {
            approvedClose = true
            root.close()
        }
    }

    function finishSave() {
        const closeNow = closeAfterSave && !noteDocument.dirty
        closeAfterSave = false
        if (closeNow)
            root.close()
        else
            Qt.callLater(() => editor.forceActiveFocus())
    }

    function saveNote() {
        if (noteDocument.hasFile && !(closeAfterSave && noteDocument.externalChange)) {
            noteDocument.save(editor.text)
            finishSave()
        } else {
            saveDialog.open()
        }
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
    Shortcut { enabled: root.canStepFind; sequences: [StandardKey.FindNext]; onActivated: root.stepFind(false) }
    Shortcut { enabled: root.canStepFind; sequences: [StandardKey.FindPrevious]; onActivated: root.stepFind(true) }
    Shortcut { enabled: notesWindows ? notesWindows.canOpenWindow : false; sequence: "Ctrl+Shift+N"; onActivated: notesWindows.newWindow() }

    Dialogs.FileDialog {
        id: openDialog
        title: qsTr("Open Note")
        currentFolder: root.documentMode ? noteDocument.folder : ""
        onAccepted: noteDocument.openNote(selectedFile)
    }

    Dialogs.FileDialog {
        id: saveDialog
        title: qsTr("Save Note")
        fileMode: Dialogs.FileDialog.SaveFile
        currentFolder: root.documentMode ? noteDocument.folder : ""
        defaultSuffix: "txt"
        onAccepted: {
            noteDocument.save(editor.text, selectedFile)
            root.finishSave()
        }
        onRejected: { root.closeAfterSave = false; editor.forceActiveFocus() }
    }

    Dialog {
        id: discardDialog
        readonly property real layoutWidth: Math.min(320, root.width - 2 * root.bodyInset)
        readonly property bool saveInBody: root.discardAction === "close" && layoutWidth < 272
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: layoutWidth
        title: root.discardAction === "close" ? qsTr("Save before closing?") : qsTr("Discard unsaved changes?")
        modal: true
        focus: true
        standardButtons: Dialog.Discard | Dialog.Cancel |
            (root.discardAction === "close" && !saveInBody ? Dialog.Save : 0)
        contentItem: Column {
            spacing: theme.tokens.space.xs
            Label {
                visible: !discardDialog.saveInBody || root.height > 200
                width: discardDialog.layoutWidth - discardDialog.leftPadding - discardDialog.rightPadding
                text: qsTr("Changes since the last save will be lost.")
                wrapMode: Text.WordWrap
            }
            Button {
                id: compactSaveBeforeClose
                visible: discardDialog.saveInBody
                width: discardDialog.layoutWidth - discardDialog.leftPadding - discardDialog.rightPadding
                text: qsTr("Save")
                onClicked: discardDialog.accept()
            }
        }
        onDiscarded: root.runDocumentAction(root.discardAction)
        onAccepted: { root.closeAfterSave = true; root.saveNote() }
        onRejected: Qt.callLater(() => editor.forceActiveFocus())
    }

    Dialog {
        id: comparison
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: root.width - 12
        height: root.height - 12
        modal: true
        focus: true
        title: qsTr("Compare changes")
        standardButtons: Dialog.Close
        property var disk: ({})
        onAboutToShow: disk = noteDocument.diskPreview()
        onClosed: { disk = ({}); editor.forceActiveFocus() }
        contentItem: GridLayout {
            columns: root.compact ? 1 : 2
            Repeater {
                model: comparison.visible ? 2 : 0
                ColumnLayout {
                    required property int index
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.preferredWidth: 1
                    Layout.preferredHeight: 1
                    Label {
                        id: versionLabel
                        text: index === 0 ? qsTr("In Notes") : qsTr("On disk")
                    }
                    ScrollView {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        Layout.minimumWidth: 0
                        Layout.minimumHeight: 0
                        TextArea {
                            readOnly: true
                            Accessible.name: versionLabel.text
                            textFormat: TextEdit.PlainText
                            text: index === 0 ? editor.text : comparison.disk.text ?? qsTr("File unavailable")
                            wrapMode: TextEdit.Wrap
                        }
                    }
                }
            }
        }
    }

    Connections {
        target: noteDocument
        function onReplaceText(text, view) { root.replaceEditorDocument(text, view, true) }
    }

    function buttonGeometry(button) {
        const point = button.mapToItem(null, 0, 0)
        return {x: point.x, y: point.y, width: button.width, height: button.height,
            visible: button.visible, enabled: button.enabled}
    }

    Action { id: newNote; text: qsTr("New"); enabled: root.canEditDocument; onTriggered: root.requestDocumentAction("new") }
    Action { id: openNote; text: qsTr("Open…"); enabled: root.canEditDocument; onTriggered: root.requestDocumentAction("open") }
    Action { id: saveNoteAction; text: qsTr("Save"); enabled: root.canEditDocument; onTriggered: root.saveNote() }
    Action { id: saveNoteAs; text: qsTr("Save As…"); enabled: root.canEditDocument; onTriggered: saveDialog.open() }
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
                id: exportedFileMenu
                onAboutToShow: chrome.presentedMenu = exportedFileMenu
                onAboutToHide: if (chrome.presentedMenu === exportedFileMenu) chrome.presentedMenu = null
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
                id: exportedEditMenu
                onAboutToShow: chrome.presentedMenu = exportedEditMenu
                onAboutToHide: if (chrome.presentedMenu === exportedEditMenu) chrome.presentedMenu = null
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
                NoteMenuItem { label: qsTr("Find next"); keyHint: StandardKey.FindNext; enabled: root.canStepFind; onTriggered: root.stepFind(false) }
                NoteMenuItem { label: qsTr("Find previous"); keyHint: StandardKey.FindPrevious; enabled: root.canStepFind; onTriggered: root.stepFind(true) }
            }
            Platform.Menu {
                id: exportedViewMenu
                onAboutToShow: chrome.presentedMenu = exportedViewMenu
                onAboutToHide: if (chrome.presentedMenu === exportedViewMenu) chrome.presentedMenu = null
                title: qsTr("View")
                NoteMenuItem { label: qsTr("Zoom In"); keyHint: "Ctrl+="; enabled: root.zoomSteps < 12; onTriggered: root.zoomTo(root.zoomSteps + 1) }
                NoteMenuItem { label: qsTr("Zoom Out"); keyHint: "Ctrl+-"; enabled: root.zoomSteps > -4; onTriggered: root.zoomTo(root.zoomSteps - 1) }
                NoteMenuItem { label: qsTr("Actual Size"); keyHint: "Ctrl+0"; enabled: root.zoomSteps !== 0; onTriggered: root.zoomTo(0) }
            }
        }
    }
    Action {
        id: createWindow
        text: qsTr("New Window")
        enabled: notesWindows ? notesWindows.canOpenWindow : false
        onTriggered: notesWindows.newWindow()
    }
    Action {
        id: reopenWindows
        text: qsTr("Recover Other Windows")
        enabled: notesWindows ? notesWindows.hasOtherWindows : false
        onTriggered: notesWindows.recoverWindows()
    }
    Action { id: recoverDraft; text: qsTr("Recover Draft"); enabled: root.draftPending; onTriggered: noteDocument.recoverDraft() }
    Action {
        id: discardDraft
        text: qsTr("Discard Draft…")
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
            PanelSymbol {
                anchors.centerIn: parent
                glyph: tool.symbol
                ink: !tool.enabled ? theme.tokens.colors.disabled
                    : tool.hovered ? theme.tokens.colors.text : chrome.captionInk
                scale: 20 / width
            }
        }
    }

    component NoteActionRow: MenuItem {
        id: command
        required property string symbol
        readonly property bool selected: enabled && (highlighted || down)
        readonly property color ink: !enabled ? theme.tokens.colors.disabled
            : selected ? theme.tokens.colors.onAccent : theme.tokens.colors.text
        visible: enabled
        implicitHeight: root.height < 190 ? 24 : 28
        height: visible ? implicitHeight : 0
        padding: 0
        hoverEnabled: true
        background: Rectangle {
            radius: 7
            color: command.selected ? theme.tokens.colors.accent : "transparent"
            border.width: theme.highContrast && command.selected ? 2 : 0
            border.color: theme.tokens.colors.onAccent
        }
        contentItem: Item {
            PanelSymbol {
                x: 17 - width / 2
                anchors.verticalCenter: parent.verticalCenter
                glyph: command.symbol
                ink: command.ink
                scale: 16 / width
            }
            Label {
                x: 32
                width: Math.max(0, parent.width - x - 6)
                anchors.verticalCenter: parent.verticalCenter
                text: command.text
                textFormat: Text.PlainText
                elide: Text.ElideRight
                font.pixelSize: theme.tokens.font.body
                color: command.ink
                Accessible.ignored: true
            }
        }
    }

    component ToolGroup: Item {
        default property alias buttons: groupRow.data
        implicitWidth: groupRow.width + 4
        implicitHeight: face.height
        Luma.ToolbarSurface {
            id: face
            width: parent.width
            appearance: theme
            emphasis: chrome.emphasis
        }
        Row {
            id: groupRow
            anchors.centerIn: parent
        }
    }

    readonly property bool immersive: !documentMode && visibility === Window.FullScreen
    // Observe the edge without grabbing editor input. Keep the header in the
    // window for shortcuts, and slide it out of hit testing while reading.
    Item {
        parent: chrome.parent
        width: parent.width
        height: chrome.height
        z: chrome.z + 1
        visible: root.immersive
        HoverHandler { id: edgeHover }
    }
    header: Luma.WindowTitleBar {
        id: chrome
        revealPointer: root.immersive ? edgeHover : null
        transform: Translate { y: root.immersive && !edgeHover.hovered && !chrome.menuVisible ? -chrome.height : 0 }
        targetWindow: root
        appearance: theme
        documentModified: root.documentMode && noteDocument.dirty
        readonly property bool integrated: root.documentMode
        readonly property string noteTitle: !integrated ? "" : noteDocument.hasFile ? noteDocument.name : qsTr("Untitled")
        readonly property bool meetsPaper: !root.findOpen && !messageRow.visible && !diskNotice.visible
            && (root.compact || (!root.draftPending && !reopenWindows.enabled))
        contentFill: meetsPaper ? theme.tokens.colors.surface : theme.tokens.colors.window
        contentTintAtTop: materialActive || targetWindow.visibility !== Window.Windowed ? 0 : 0.72
        stackedCaption: integrated && root.compact && dragEnd - dragStart - 4 < 70
        displayCaption: stackedCaption ? noteTitle : integrated ? "" : caption
        dragEnd: integrated ? tools.x - 6 : width - resizeFrame.corner
        Label {
            visible: chrome.integrated && !chrome.stackedCaption
            x: chrome.dragStart + 4
            width: Math.max(0, chrome.dragEnd - x)
            anchors.verticalCenter: parent.verticalCenter
            text: visible ? chrome.noteTitle : ""
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
            font.pixelSize: theme.tokens.font.body
            font.weight: Font.DemiBold
            color: chrome.captionInk
        }
        Row {
            id: tools
            visible: chrome.integrated
            anchors.right: parent.right
            anchors.rightMargin: root.compact ? 8 : 12
            anchors.verticalCenter: parent.verticalCenter
            anchors.verticalCenterOffset: -chrome.captionBand / 2
            spacing: 7
            ToolGroup {
                visible: !root.compact && root.canEditDocument
                NoteTool { id: newButton; symbol: "compose"; action: newNote }
                NoteTool { id: openButton; symbol: "folder"; action: openNote }
                NoteTool { id: saveButton; symbol: "save"; action: saveNoteAction }
                NoteTool { id: saveAsNote; symbol: "save_as"; action: saveNoteAs }
            }
            ToolGroup {
                visible: !root.compact && notesWindows !== null
                NoteTool { id: newNoteWindow; symbol: "new_window"; action: createWindow }
            }
            ToolGroup {
                visible: !root.compact && root.canEditDocument
                NoteTool { id: findButton; symbol: "search"; action: findInNote }
            }
            ToolGroup {
                visible: root.compact
                NoteTool {
                    id: compactFind
                    width: 26
                    visible: findInNote.enabled
                    symbol: "search"
                    action: findInNote
                    Accessible.name: qsTr("Find in note")
                }
                NoteTool {
                    id: actionsButton
                    width: 26
                    symbol: "more"
                    text: qsTr("Note actions")
                    onClicked: noteActions.open()
                    Menu {
                        id: noteActions
                        x: actionsButton.width - width
                        y: actionsButton.height
                        width: Math.min(220, root.width - 12)
                        height: Math.min(implicitHeight, root.height - 12)
                        margins: 6
                        padding: 5
                        background: Luma.MenuSurface { appearance: theme }
                        NoteActionRow { symbol: "compose"; action: newNote }
                        NoteActionRow { symbol: "folder"; action: openNote }
                        NoteActionRow { id: menuSave; symbol: "save"; action: saveNoteAction }
                        NoteActionRow { symbol: "save_as"; action: saveNoteAs }
                        NoteActionRow { id: menuNewWindow; symbol: "new_window"; action: createWindow; visible: true }
                        NoteActionRow { symbol: "restore_application"; action: reopenWindows }
                        NoteActionRow { symbol: "undo"; action: recoverDraft }
                        NoteActionRow { symbol: "trash"; action: discardDraft }
                    }
                }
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
                const save = discardDialog.saveInBody ? compactSaveBeforeClose : discardDialog.standardButton(Dialog.Save)
                if (save)
                    state.saveBeforeClose = buttonGeometry(save)
            }
            if (draftPending && !compact)
                state.recoverNote = buttonGeometry(recoverNote)
            if (canEditDocument && !compact) {
                state.newNote = buttonGeometry(newButton)
                state.openNote = buttonGeometry(openButton)
                state.saveNote = buttonGeometry(saveButton)
                state.saveAsNote = buttonGeometry(saveAsNote)
                state.findNote = buttonGeometry(findButton)
            }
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
                state.noteSize = {width: root.width, height: root.height}
                if (diskNotice.visible) {
                    state.reloadNote = buttonGeometry(reloadButton)
                    state.compareNote = buttonGeometry(compareButton)
                    state.comparing = comparison.visible
                }
                state.editorPixels = editor.font.pixelSize
                state.noteEditor = buttonGeometry(noteScroll)
                state.editorView = currentEditorView()
                if (findOpen) {
                    const selected = findMatch && editor.selectionStart === findMatch.start
                        && editor.selectionEnd === findMatch.end
                    const rect = selected ? editor.positionToRectangle(findMatch.start) : null
                    const flick = noteScroll.contentItem
                    state.find = {field: buttonGeometry(findQuery), focused: findQuery.activeFocus,
                        previous: buttonGeometry(previousMatch), next: buttonGeometry(nextMatch),
                        dismiss: buttonGeometry(dismissFind),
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
        anchors.margins: root.immersive ? 0 : 1
        anchors.topMargin: root.immersive ? -chrome.height : chrome.meetsPaper && chrome.blended ? 0 : anchors.margins
        spacing: root.compact ? theme.tokens.space.sm : theme.tokens.space.xl
        // Keep auxiliary rows clear of the frame while the editor fills the body.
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
        Flow {
            id: diskNotice
            Layout.fillWidth: true
            Layout.leftMargin: root.bodyInset
            Layout.rightMargin: root.bodyInset
            visible: root.canEditDocument && noteDocument.externalChange
            spacing: theme.tokens.space.xs
            Label {
                text: qsTr("File changed on disk")
                color: theme.tokens.colors.errorStrong
                height: reloadButton.height
                verticalAlignment: Text.AlignVCenter
                Accessible.role: Accessible.AlertMessage
            }
            Button { id: compareButton; text: qsTr("Compare"); onClicked: comparison.open() }
            Button { id: reloadButton; text: qsTr("Reload"); onClicked: root.requestDocumentAction("reload") }
            Button { action: saveNoteAs }
        }
        Label {
            id: messageRow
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
                Layout.preferredHeight: 32
                leftPadding: width >= 112 ? 33 : rightPadding
                rightPadding: width < 100 ? 8 : 10
                font.pixelSize: theme.tokens.font.body
                color: theme.tokens.colors.text
                placeholderTextColor: theme.tokens.colors.muted
                verticalAlignment: TextInput.AlignVCenter
                background: Rectangle {
                    radius: height / 2
                    color: theme.tokens.colors.surface
                    border.width: findQuery.activeFocus ? 2 : 1
                    border.color: findQuery.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                    PanelSymbol {
                        visible: findQuery.width >= 112
                        anchors.left: parent.left
                        anchors.leftMargin: 10
                        anchors.verticalCenter: parent.verticalCenter
                        glyph: "search"
                        ink: theme.tokens.colors.muted
                    }
                }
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
            ToolGroup {
                id: findTools
                // Match the compact title-bar targets so short queries remain readable.
                readonly property int buttonWidth: root.width < 220 ? 26 : 32
                NoteTool {
                    id: previousMatch
                    width: findTools.buttonWidth
                    symbol: "back"
                    text: qsTr("Find previous")
                    enabled: root.canStepFind
                    onClicked: root.stepFind(true)
                }
                NoteTool {
                    id: nextMatch
                    width: findTools.buttonWidth
                    symbol: "disclosure"
                    text: qsTr("Find next")
                    enabled: root.canStepFind
                    onClicked: root.stepFind(false)
                }
                NoteTool {
                    id: dismissFind
                    width: findTools.buttonWidth
                    symbol: "close"
                    text: qsTr("Close find")
                    onClicked: root.closeFind()
                }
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
            Luma.PixelScroll {
                view: noteScroll.contentItem
                enabled: bottom > view.originY
                reduceMotion: theme.reduceMotion
                stretchLimit: 0
            }
            TextArea {
                id: editor
                objectName: "editor"
                focus: true
                readOnly: root.draftPending
                Accessible.name: qsTr("Note text")
                placeholderText: root.documentMode && noteDocument.temporary && !noteDocument.hasFile
                    ? qsTr("Temporary note · Press Ctrl+S to save a file") : qsTr("Start writing…")
                font: root.zoomSteps ? theme.scaledEditorFont(root.zoomSteps) : theme.editorFont
                padding: root.immersive ? 24 : root.compact ? 6 : 20
                topPadding: root.immersive ? chrome.height + 8 : padding
                background: Rectangle {
                    color: theme.tokens.colors.surface
                    radius: root.visibility === Window.Windowed ? theme.tokens.radius.window : 0
                    topLeftRadius: 0
                    topRightRadius: 0
                }
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.Wrap
                persistentSelection: root.documentMode
                // Observe the native selection without taking the grab from TextArea.
                // The pointer stops generating moves when held at the viewport edge.
                PointHandler {
                    id: selectionDrag
                    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                    acceptedButtons: Qt.LeftButton
                    readonly property real travel: Math.abs(point.scenePosition.y - point.scenePressPosition.y)
                }
                Timer {
                    interval: 32
                    repeat: true
                    readonly property var viewport: noteScroll.contentItem
                    readonly property point pointer: viewport.mapFromItem(null, selectionDrag.point.scenePosition)
                    readonly property real edge: Math.min(16, viewport.height / 4)
                    readonly property real distance: pointer.y < edge ? pointer.y - edge
                        : Math.max(0, pointer.y - viewport.height + edge)
                    readonly property real bottom: viewport.originY + Math.max(0, viewport.contentHeight - viewport.height)
                    running: selectionDrag.active && selectionDrag.travel >= Qt.styleHints.startDragDistance
                        && root.active && editor.activeFocus && !root.applyingEditorView
                        && (distance < 0 ? viewport.contentY > viewport.originY
                            : distance > 0 && viewport.contentY < bottom)
                    onTriggered: {
                        const step = Math.sign(distance) * Math.min(24, Math.ceil(Math.abs(distance) / 2))
                        const target = Math.max(viewport.originY, Math.min(bottom, viewport.contentY + step))
                        const y = Math.max(0, Math.min(viewport.height, pointer.y)) + target - viewport.contentY
                        const hit = editor.mapFromItem(viewport, pointer.x, y)
                        editor.moveCursorSelection(editor.positionAt(hit.x, hit.y))
                        // TextArea also reveals its caret with padding. Keep one
                        // bounded step per tick, including on a line transition.
                        viewport.contentY = target
                    }
                }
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
