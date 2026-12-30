import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Qt.labs.folderlistmodel
import "../ui/Luma" as Luma
import "../files" as Files

ApplicationWindow {
    id: picker
    required property var document
    required property var editorItem
    required property var handleEditKey
    required property var workArea
    signal saved()
    signal dismissed()
    property bool saving: false
    property bool exporting: false
    property bool expanded: false
    property bool repositioning: false
    readonly property bool browsing: !saving || expanded
    readonly property bool small: width < 430 || height < 165 || (browsing && height < 330)
    readonly property bool promptOpen: confirm.visible || newFolder.visible || where.popup.visible
    // Only the field identity crosses the collaboration boundary, never the suggested name.
    readonly property string saveTarget: confirm.visible ? "save_replace"
        : !promptOpen && fileName.activeFocus ? "save_name" : "save"
    // An unmapped transient can still share shortcuts with its parent.
    readonly property bool canNavigate: visible && !promptOpen
    readonly property var favorites: document ? document.places : []
    readonly property string homePath: favorites.length ? favorites[0].path : ""
    property var location: ({})
    property string error: ""
    property string chosenName: ""
    readonly property var colors: theme.tokens.colors
    readonly property string name: {
        const input = fileName.text
        if (!input || input === "." || input === "..") return input
        if (exporting) return input.toLowerCase().endsWith(".pdf") ? input : input + ".pdf"
        return input.includes(".") || input === chosenName ? input : input + ".txt"
    }
    readonly property string target: (location.path === "/" ? "/" : location.path + "/") + name
    readonly property string displayTarget: homePath && target.startsWith(homePath + "/")
        ? "~" + target.substring(homePath.length) : target
    readonly property bool canSubmit: !location.error && !editingPath
        && (saving ? !!fileName.text.trim() : !!listing.currentItem)
    property bool editingPath: false
    property bool showHidden: false

    title: exporting ? qsTr("Save PDF") : saving ? qsTr("Save Note") : qsTr("Open Note")
    flags: Qt.Dialog
    modality: Qt.WindowModal
    width: Math.min(!saving ? 600 : expanded ? 664 : 454, workArea?.width || 600)
    height: Math.min(!saving ? 400 : expanded ? 472 : 184, workArea?.height || 400)
    minimumWidth: Math.min(280, workArea?.width || 280)
    minimumHeight: Math.min(154, workArea?.height || 154)
    palette: Luma.ControlPalette { appearance: theme }
    color: "transparent"
    background: Rectangle {
        color: picker.colors.window
        radius: picker.saving ? theme.tokens.radius.panel : theme.tokens.radius.control
        border.color: picker.colors.border
    }

    function open(save, pdf = false) {
        if (visible) return
        expanded = false
        saving = save
        exporting = pdf
        if (exporting) {
            chooseFile(document.hasFile ? document.name : qsTr("Untitled"))
        } else {
            chooseFile(saving && document.hasFile ? document.name : "")
            if (saving && !document.hasFile) fileName.text = qsTr("Untitled")
        }
        visit(saving && notesWindows ? notesWindows.initialSaveFolder(document.folder) : document.folder)
        show()
        requestActivate()
        if (saving) focusName()
    }

    function focusName() {
        fileName.forceActiveFocus(Qt.ShortcutFocusReason)
        const dot = fileName.text.lastIndexOf(".")
        fileName.select(0, dot > 0 ? dot : fileName.length)
    }

    function resumeName() {
        if (!saving || editingPath || promptOpen) return
        if (!document.hasFile && !chosenName && fileName.text === qsTr("Untitled"))
            focusName()
        else
            fileName.forceActiveFocus()
    }

    function focusListing() {
        if (listing.count && listing.currentIndex < 0) listing.currentIndex = 0
        listing.forceActiveFocus(Qt.ShortcutFocusReason)
        listing.suggestName()
    }

    function visit(path, create = false) {
        showLocation(document.inspectFolder(path, create))
    }

    function showLocation(folder) {
        editingPath = false
        error = ""
        location = folder
        address.text = location.path
        address.cursorPosition = address.length
        listing.currentIndex = -1
        if (saving) resumeName()
        else listing.forceActiveFocus()
    }

    function setExpanded(showBrowser) {
        if (expanded === showBrowser) return
        // Wayland places a transient relative to its parent when it maps.
        // Growing the surface in place would push Save underneath the Dock.
        repositioning = true
        hide()
        expanded = showBrowser
        editingPath = false
        address.text = location.path
        show()
        requestActivate()
        repositioning = false
        resumeName()
    }

    function dismiss() {
        hide()
        dismissed()
    }

    function submit(replace = false) {
        if (!canSubmit) return
        if (!saving) {
            listing.entry.activate()
            return
        }
        const result = exporting ? document.exportPdf(location.path, name, replace)
            : document.saveAs(editorItem.text, location.path, name, replace)
        if (result.confirm) {
            confirm.open()
        } else if (result.saved) {
            if (!exporting && notesWindows) notesWindows.rememberSaveFolder(location.path)
            hide()
            saved()
        } else {
            if (result.refresh) visit(location.path)
            else error = result.error
            focusName()
        }
    }

    onClosing: dismissed()
    onVisibleChanged: if (!visible && !repositioning) {
        confirm.close()
        newFolder.close()
        where.popup.close()
        editingPath = false
        location = ({})
        error = ""
    }
    Shortcut {
        sequences: ["Ctrl+W", "Meta+W"]
        enabled: picker.canNavigate
        autoRepeat: false
        onActivated: picker.dismiss()
    }
    Shortcut {
        sequence: "Escape"
        autoRepeat: false
        enabled: picker.canNavigate
        onActivated: {
            if (picker.editingPath) {
                picker.visit(picker.location.path)
                if (picker.saving) picker.focusName()
            } else if (picker.saving && (listing.activeFocus || places.activeFocus)) {
                listing.currentIndex = -1
                picker.focusName()
            } else picker.dismiss()
        }
    }
    Shortcut {
        sequences: ["Alt+Up", "Ctrl+Up", "Meta+Up"]
        enabled: picker.canNavigate && picker.location.path !== "/"
        onActivated: picker.visit(picker.location.parent)
    }
    Shortcut {
        sequences: ["Ctrl+Down", "Meta+Down"]
        enabled: picker.canNavigate && picker.browsing && !picker.editingPath && listing.visible
        onActivated: {
            if (listing.activeFocus && listing.entry?.fileIsDir) listing.entry.activate()
            else picker.focusListing()
        }
    }
    function editLocation() {
        if (picker.saving) {
            picker.setExpanded(true)
            picker.editingPath = true
        }
        address.forceActiveFocus()
        address.selectAll()
    }
    Shortcut {
        sequences: ["Ctrl+L", "Ctrl+Shift+G", "Meta+Shift+G"]
        enabled: picker.canNavigate
        onActivated: picker.editLocation()
    }
    component PlaceShortcut: Shortcut {
        required property string place
        readonly property var destination: picker.favorites.find(p => p.icon === place)
        enabled: picker.canNavigate && !!destination
        onActivated: picker.visit(destination.path)
    }
    PlaceShortcut { sequences: ["Ctrl+Shift+H", "Meta+Shift+H"]; place: "Home" }
    PlaceShortcut { sequences: ["Ctrl+Shift+D", "Meta+Shift+D"]; place: "Desktop" }
    PlaceShortcut { sequences: ["Ctrl+Shift+O", "Meta+Shift+O"]; place: "Documents" }
    PlaceShortcut { sequences: ["Ctrl+Alt+L", "Meta+Alt+L"]; place: "Downloads" }
    Shortcut {
        sequences: ["Ctrl+H", "Ctrl+Shift+.", "Meta+Shift+."]
        enabled: picker.canNavigate && picker.browsing
        onActivated: picker.showHidden = !picker.showHidden
    }
    Shortcut {
        sequences: ["Ctrl+Shift+N", "Meta+Shift+N"]
        enabled: picker.canNavigate && picker.saving && !picker.location.error && !picker.editingPath
        onActivated: {
            picker.setExpanded(true)
            newFolder.open()
        }
    }

    // Do not scan the process working directory while the dialog is closed.
    Loader {
        id: folderModel
        active: picker.visible && picker.browsing && !!picker.location.url && !picker.location.error
        sourceComponent: FolderListModel {
            folder: picker.location.url || ""
            showDirsFirst: true
            sortCaseSensitive: false
            showHidden: picker.showHidden
        }
    }

    component PanelField: TextField {
        id: field
        Keys.onPressed: event => picker.handleEditKey(field, event)
        selectByMouse: true
        leftPadding: 9
        rightPadding: 9
        color: picker.colors.text
        background: Rectangle {
            color: picker.colors.surface
            radius: theme.tokens.radius.medium
            border.color: parent.activeFocus ? picker.colors.focus : picker.colors.border
            border.width: parent.activeFocus || theme.highContrast ? 2 : 1
        }
    }

    component PanelButton: Luma.ActionButton {
        appearance: theme
        Layout.preferredHeight: picker.small ? 25 : 29
        Layout.preferredWidth: picker.width < 330 ? 70 : 86
        Keys.onReturnPressed: event => { if (!event.isAutoRepeat) click() }
        Keys.onEnterPressed: event => { if (!event.isAutoRepeat) click() }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: picker.small ? 6 : picker.saving ? 18 : 10
        spacing: picker.small ? 4 : picker.saving ? 10 : 6
        GridLayout {
            visible: picker.saving
            Layout.alignment: Qt.AlignHCenter
            Layout.fillWidth: true
            Layout.maximumWidth: 397
            Layout.minimumWidth: 0
            columns: 3
            columnSpacing: picker.small ? 5 : 9
            rowSpacing: picker.small ? 5 : 11
            Label {
                visible: picker.width >= 310
                Layout.alignment: Qt.AlignRight
                text: qsTr("Save As:")
            }
            PanelField {
                id: fileName
                objectName: "noteSaveName"
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                Layout.columnSpan: picker.width >= 310 ? 2 : 3
                Layout.preferredHeight: picker.small ? 26 : 31
                Accessible.name: qsTr("File name")
                placeholderText: picker.exporting ? qsTr("Name your PDF") : qsTr("Name your note")
                // Remember a whole-stem selection before typing, paste or IME
                // commit replaces it. A caret parked at the dot is not a selection.
                property bool stemSelected: false
                property bool editingStem: false
                property int retainedLength: 0
                // Undo can restore a selection without selectedTextChanged.
                // textEdited arrives before textChanged for the next edit.
                onTextChanged: rememberSelection()
                onSelectedTextChanged: rememberSelection()
                function rememberSelection() {
                    retainedLength = text.length - selectedText.length
                    const dot = text.lastIndexOf(".")
                    stemSelected = dot > 0 && selectedText === text.substring(0, dot)
                        && (cursorPosition === dot || cursorPosition === 0)
                }
                onTextEdited: {
                    picker.error = ""
                    listing.currentIndex = -1
                    const suggested = picker.chosenName
                    const dot = suggested.lastIndexOf(".")
                    if (dot <= 0 || dot === suggested.length - 1) return
                    const suffix = suggested.substring(dot)
                    const folded = suffix.toLowerCase()
                    // A correction inside the stem still leaves the original
                    // extension untouched. Editing past the dot ends this edit.
                    const boundary = length - suffix.length
                    editingStem = (stemSelected || editingStem) && cursorPosition <= boundary
                        && text.toLowerCase().endsWith(folded)
                    if (!editingStem || inputMethodComposing || length <= 2 * suffix.length
                            || !text.toLowerCase().endsWith(folded + folded)) return
                    // A deletion or undo can restore two intentional suffixes.
                    // Only trim after inserting text at the original boundary.
                    editingStem = false
                    if (cursorPosition === boundary && !selectedText.length && length > retainedLength)
                        remove(cursorPosition, length)
                }
                onAccepted: picker.submit()
                Keys.onDownPressed: event => {
                    event.accepted = picker.expanded && listing.visible && !picker.editingPath
                    if (event.accepted) picker.focusListing()
                }
            }

            Label {
                visible: picker.width >= 310
                Layout.alignment: Qt.AlignRight
                text: qsTr("Where:")
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                Layout.columnSpan: picker.width >= 310 ? 1 : 2
                Luma.ActionButton {
                    visible: picker.expanded
                    appearance: theme
                    text: "↑"
                    Layout.preferredWidth: 30
                    Layout.preferredHeight: 29
                    Accessible.name: qsTr("Parent folder")
                    enabled: picker.location.path !== "/"
                    onClicked: picker.visit(picker.location.parent)
                }
                NoteSaveLocation {
                    id: where
                    objectName: "noteSaveLocation"
                    Accessible.name: qsTr("Where:")
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.preferredHeight: picker.small ? 26 : 29
                    favorites: picker.favorites
                    folder: picker.location.path || ""
                    otherLabel: qsTr("Other…")
                    ToolTip.text: qsTr("Go to Folder…") + "  Ctrl+Shift+G"
                    ToolTip.visible: hovered && !picker.promptOpen
                    ToolTip.delay: 650
                    compact: !picker.expanded
                    onPicked: path => {
                        picker.visit(path)
                        // The menu releases its focus grab after activation.
                        Qt.callLater(picker.resumeName)
                    }
                    onBrowse: picker.expanded ? picker.editLocation() : picker.setExpanded(true)
                }
            }
            ToolButton {
                id: disclosure
                objectName: "noteSaveDisclosure"
                Layout.preferredWidth: 29
                Layout.preferredHeight: 29
                Accessible.name: picker.expanded ? qsTr("Show fewer options") : qsTr("Show more options")
                ToolTip.text: Accessible.name
                ToolTip.visible: hovered
                ToolTip.delay: 550
                onClicked: picker.setExpanded(!picker.expanded)
                background: Rectangle {
                    radius: theme.tokens.radius.medium
                    color: disclosure.down ? picker.colors.selection : picker.colors.surface
                    border.color: disclosure.visualFocus ? picker.colors.focus : picker.colors.border
                    border.width: disclosure.visualFocus || theme.highContrast ? 2 : 1
                }
                Luma.SubmenuChevron {
                    anchors.centerIn: parent
                    rotation: picker.expanded ? -90 : 90
                    ink: picker.colors.text
                }
            }
        }
        RowLayout {
            visible: !picker.saving || picker.editingPath
            Layout.fillWidth: true
            Luma.ActionButton {
                appearance: theme
                visible: !picker.saving
                text: "↑"
                Accessible.name: qsTr("Parent folder")
                enabled: picker.location.path !== "/"
                onClicked: picker.visit(picker.location.parent)
            }
            PanelField {
                id: address
                objectName: "noteSavePath"
                persistentSelection: true
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                Accessible.name: qsTr("Folder path")
                onTextEdited: picker.editingPath = true
                onAccepted: picker.visit(text.startsWith("/") || text.startsWith("~/") || text === "~"
                                         ? text : picker.location.path + "/" + text)
            }
            Luma.ActionButton {
                appearance: theme
                visible: picker.editingPath
                text: qsTr("Go")
                onClicked: address.accepted()
            }
        }

        RowLayout {
            visible: picker.browsing
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 6
            ListView {
                id: places
                visible: picker.width > 335
                Layout.preferredWidth: picker.width < 450 ? 108 : 136
                Layout.fillHeight: true
                clip: true
                model: picker.favorites
                header: Label {
                    height: picker.saving ? 26 : 0
                    visible: picker.saving
                    leftPadding: 7
                    verticalAlignment: Text.AlignVCenter
                    text: qsTr("Favorites")
                    color: picker.colors.muted
                    font.pixelSize: theme.tokens.font.small
                    font.bold: true
                }
                ScrollBar.vertical: ScrollBar {}
                delegate: ItemDelegate {
                    id: place
                    required property var modelData
                    width: places.width
                    height: 33
                    highlighted: picker.location.path === modelData.path
                    Accessible.name: modelData.label
                    onClicked: picker.visit(modelData.path)
                    background: Rectangle {
                        radius: 6
                        color: place.highlighted ? picker.colors.selection : place.hovered ? picker.colors.sidebar : "transparent"
                        border.color: place.visualFocus ? picker.colors.focus : "transparent"
                    }
                    contentItem: RowLayout {
                        Files.PlaceSymbol {
                            location: place.modelData.icon
                            ink: picker.colors.accent
                        }
                        Label {
                            text: place.modelData.label
                            color: picker.colors.text
                            elide: Text.ElideRight
                            Layout.fillWidth: true
                        }
                    }
                }
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 0
                color: picker.colors.surface
                border.color: picker.colors.border
                radius: 6
                clip: true
                RowLayout {
                    id: columns
                    spacing: 14
                    visible: picker.saving && !picker.location.error && listing.count && parent.height > 110
                    height: visible ? 26 : 0
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.margins: 10
                    Label { text: qsTr("Name"); Layout.fillWidth: true; color: picker.colors.muted }
                    Label {
                        visible: listing.width > 370
                        Layout.preferredWidth: 80
                        horizontalAlignment: Text.AlignRight
                        text: qsTr("Size")
                        color: picker.colors.muted
                    }
                    Label {
                        visible: listing.width > 315
                        Layout.preferredWidth: 132
                        text: qsTr("Date Modified")
                        color: picker.colors.muted
                    }
                }
                ListView {
                    id: listing
                    objectName: "noteSaveListing"
                    anchors.fill: parent
                    anchors.margins: 3
                    anchors.topMargin: 3 + columns.height
                    clip: true
                    visible: !picker.location.error
                    model: folderModel.item
                    activeFocusOnTab: true
                    onActiveFocusChanged: if (activeFocus && count && currentIndex < 0) currentIndex = 0
                    onCountChanged: if (activeFocus && count && currentIndex < 0) currentIndex = 0
                    ScrollBar.vertical: ScrollBar {}
                    readonly property Entry entry: currentItem as Entry
                    // Model refreshes and focus changes must not replace a typed name.
                    function suggestName() {
                        if (picker.saving && entry && !entry.fileIsDir)
                            picker.chooseFile(entry.fileName)
                    }
                    function step(event, forward) {
                        event.accepted = picker.saving && event.modifiers === Qt.NoModifier
                        if (!event.accepted) return
                        if (forward) incrementCurrentIndex()
                        else decrementCurrentIndex()
                        suggestName()
                    }
                    Keys.onUpPressed: event => step(event, false)
                    Keys.onDownPressed: event => step(event, true)
                    Keys.onReturnPressed: if (entry) entry.activate()
                    Keys.onEnterPressed: if (entry) entry.activate()
                    delegate: Entry {}
                    component Entry: ItemDelegate {
                        id: row
                        required property int index
                        required property string fileName
                        required property bool fileIsDir
                        required property url fileUrl
                        required property string filePath
                        required property date fileModified
                        required property double fileSize
                        width: listing.width
                        height: 34
                        focusPolicy: Qt.NoFocus
                        highlighted: ListView.isCurrentItem
                        Accessible.name: fileName
                        function activate() {
                            if (fileIsDir) picker.visit(filePath)
                            else if (picker.saving) {
                                // Never change the displayed destination and write
                                // it in the same keystroke, even after a refresh.
                                if (picker.name === picker.suggestion(fileName)) picker.submit()
                                else {
                                    picker.chooseFile(fileName)
                                    picker.focusName()
                                }
                            } else {
                                picker.document.openNote(fileUrl)
                                picker.dismiss()
                            }
                        }
                        onClicked: {
                            listing.currentIndex = index
                            listing.forceActiveFocus()
                            if (picker.saving && !fileIsDir) picker.chooseFile(fileName)
                        }
                        onDoubleClicked: activate()
                        background: Rectangle {
                            radius: 4
                            color: row.highlighted ? picker.colors.accent : row.hovered ? picker.colors.selection
                                : picker.saving && row.index % 2 === 0 ? picker.colors.panel : "transparent"
                        }
                        contentItem: RowLayout {
                            spacing: picker.saving ? 14 : 6
                            Image {
                                source: row.fileIsDir ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                                sourceSize: Qt.size(20,20)
                            }
                            Label {
                                Layout.fillWidth: true
                                text: row.fileName
                                textFormat: Text.PlainText
                                elide: Text.ElideMiddle
                                color: row.highlighted ? picker.colors.onAccent : picker.colors.text
                            }
                            Label {
                                visible: listing.width > 370
                                Layout.preferredWidth: 80
                                text: row.fileIsDir ? "" : Qt.locale().formattedDataSize(row.fileSize)
                                horizontalAlignment: Text.AlignRight
                                elide: Text.ElideRight
                                color: row.highlighted ? picker.colors.onAccent : picker.colors.muted
                            }
                            Label {
                                visible: listing.width > 315
                                Layout.preferredWidth: 132
                                text: Qt.formatDateTime(row.fileModified, "yyyy-MM-dd hh:mm")
                                color: row.highlighted ? picker.colors.onAccent : picker.colors.muted
                            }
                        }
                    }
                }
                ColumnLayout {
                    anchors.centerIn: parent
                    width: parent.width - 18
                    visible: !!picker.location.error || (!listing.count
                        && (folderModel.item as FolderListModel)?.status !== FolderListModel.Loading)
                    Label {
                        Layout.fillWidth: true
                        text: picker.saving && picker.location.missing
                            ? qsTr("Create this folder or choose another location.")
                            : picker.location.error || qsTr("This folder is empty.")
                        horizontalAlignment: Text.AlignHCenter
                        wrapMode: Text.Wrap
                        color: picker.location.error ? picker.colors.errorStrong : picker.colors.muted
                    }
                    Luma.ActionButton {
                        Layout.alignment: Qt.AlignHCenter
                        visible: picker.saving && !!picker.location.missing
                        text: qsTr("Create Folder")
                        appearance: theme
                        onClicked: picker.visit(picker.location.path, true)
                    }
                }
            }
        }

        RowLayout {
            visible: picker.saving
            Layout.fillWidth: true
            Layout.fillHeight: !picker.expanded
            Layout.minimumHeight: 0
            Label {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                color: picker.error || (picker.location.error && !picker.expanded) ? picker.colors.errorStrong : picker.colors.muted
                text: picker.error || (picker.editingPath ? qsTr("Press Enter to visit this folder.")
                    : picker.location.missing && !picker.expanded ? qsTr("Create this folder or choose another location.")
                    : picker.location.error && !picker.expanded ? picker.location.error
                    : fileName.text ? picker.displayTarget : "")
                font.pixelSize: theme.tokens.font.small
                textFormat: Text.PlainText
                elide: picker.error || picker.location.error ? Text.ElideRight : Text.ElideMiddle
                ToolTip.visible: statusHover.hovered && truncated
                ToolTip.delay: 650
                ToolTip.text: text === picker.displayTarget ? picker.target : text
                HoverHandler { id: statusHover }
            }
            Luma.ActionButton {
                visible: !picker.expanded && !!picker.location.missing
                text: qsTr("Create Folder")
                appearance: theme
                onClicked: picker.visit(picker.location.path, true)
            }
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: picker.saving ? 9 : 5
            Luma.ActionButton {
                objectName: "noteNewFolder"
                visible: picker.saving && picker.expanded && picker.width > 305
                enabled: !picker.location.error && !picker.editingPath
                appearance: theme
                text: qsTr("New Folder")
                Layout.preferredHeight: picker.small ? 25 : 29
                onClicked: newFolder.open()
            }
            Item { Layout.fillWidth: true }
            PanelButton {
                objectName: "noteFileCancel"
                text: qsTr("Cancel")
                onClicked: picker.dismiss()
            }
            PanelButton {
                objectName: picker.saving ? "noteSaveSubmit" : "noteOpenSubmit"
                primary: true
                text: picker.saving ? qsTr("Save") : qsTr("Open")
                enabled: picker.canSubmit
                onClicked: picker.submit()
            }
        }
    }

    function suggestion(name) {
        if (!exporting || name.toLowerCase().endsWith(".pdf")) return name
        const dot = name.lastIndexOf(".")
        return (dot > 0 ? name.substring(0, dot) : name) + ".pdf"
    }

    function chooseFile(name) {
        error = ""
        chosenName = suggestion(name)
        fileName.editingStem = false
        fileName.text = chosenName
    }

    component Prompt: Dialog {
        id: prompt
        parent: Overlay.overlay
        anchors.centerIn: parent
        modal: true
        focus: true
        width: Math.min(380, picker.width - 20)
        padding: 15
        background: Rectangle {
            color: picker.colors.window
            border.color: picker.colors.border
            radius: theme.tokens.radius.large
        }
        header: Label {
            text: prompt.title
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
            font.bold: true
            leftPadding: 15
            rightPadding: 15
            topPadding: 13
        }
        onClosed: if (picker.visible) picker.resumeName()
    }

    Prompt {
        id: newFolder
        title: qsTr("New Folder")
        property string message: ""
        onOpened: {
            message = ""
            folderName.clear()
            folderName.forceActiveFocus()
        }
        function create() {
            if (!folderName.text.trim()) return
            const result = picker.document.createFolder(picker.location.path, folderName.text)
            if (result.error) {
                message = result.error
                folderName.selectAll()
                folderName.forceActiveFocus()
                return
            }
            picker.showLocation(result)
            close()
        }
        contentItem: ColumnLayout {
            spacing: 10
            PanelField {
                id: folderName
                Layout.fillWidth: true
                Layout.preferredHeight: 29
                Accessible.name: qsTr("Folder name")
                placeholderText: qsTr("Folder name")
                onTextEdited: newFolder.message = ""
                onAccepted: newFolder.create()
            }
            Label {
                Layout.fillWidth: true
                visible: !!text
                text: newFolder.message
                color: picker.colors.errorStrong
                wrapMode: Text.Wrap
            }
            RowLayout {
                Item { Layout.fillWidth: true }
                PanelButton { text: qsTr("Cancel"); onClicked: newFolder.close() }
                PanelButton {
                    primary: true
                    text: qsTr("Create")
                    enabled: !!folderName.text.trim()
                    onClicked: newFolder.create()
                }
            }
        }
    }

    Prompt {
        id: confirm
        title: qsTr("Replace “%1”?").arg(picker.name)
        closePolicy: Popup.CloseOnEscape
        onOpened: keepFile.forceActiveFocus(Qt.TabFocusReason)
        onClosed: {
            picker.document.cancelReplace()
            if (picker.visible) picker.focusName()
        }
        contentItem: ColumnLayout {
            spacing: 12
            Label {
                Layout.fillWidth: true
                text: picker.displayTarget
                textFormat: Text.PlainText
                maximumLineCount: 2
                elide: Text.ElideMiddle
                wrapMode: Text.WrapAnywhere
            }
            RowLayout {
                Item { Layout.fillWidth: true }
                PanelButton {
                    id: keepFile
                    objectName: "noteReplaceCancel"
                    text: qsTr("Cancel")
                    KeyNavigation.tab: replaceFile
                    onClicked: confirm.reject()
                }
                PanelButton {
                    id: replaceFile
                    objectName: "noteReplaceSubmit"
                    text: qsTr("Replace")
                    KeyNavigation.tab: keepFile
                    onClicked: confirm.accept()
                }
            }
        }
        onAccepted: picker.submit(true)
    }
}
