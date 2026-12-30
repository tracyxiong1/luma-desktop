import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import QtQml.Models
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    width: 840; height: 600
    minimumWidth: outputs.workArea.width ? 320 : 540
    minimumHeight: outputs.workArea.height ? 148 : 320
    readonly property bool compact: width < 540 || height < 300
    readonly property bool shortLayout: height < 200
    property bool nameFilterOpen: browser.nameFilter.length > 0
    readonly property bool compactFilter: compact && nameFilterOpen
    readonly property bool hasOptions: chooser.canAllowEditing || filters.count > 0 || choiceRepeater.count > 0
    title: qsTr("%1 — File Chooser").arg(chooser.title)
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    readonly property bool modalOpen: chooser.confirming || chooser.creatingFolder || placesMenu.visible || optionsPopup.visible
    header: Luma.WindowTitleBar {
        id: chrome; targetWindow: root; appearance: theme
        height: root.shortLayout ? 28 : implicitHeight
        canMinimize: false; canFullscreen: false; modalBlocked: root.modalOpen
        caption: root.compact ? chooser.title : root.title
    }
    font: theme.uiFont
    function fit() {
        let area = outputs.workArea;
        if (area.width && area.height) { width = Math.min(width, area.width); height = Math.min(height, area.height); }
    }
    function openNameFilter() {
        nameJump.clear()
        nameFilterOpen = true
        nameFilterInput.forceActiveFocus(Qt.ShortcutFocusReason)
        nameFilterInput.selectAll()
    }
    function closeNameFilter() {
        nameFilterOpen = false
        browser.setNameFilter("")
        listing.forceActiveFocus(Qt.ShortcutFocusReason)
    }
    Component.onCompleted: listing.forceActiveFocus()
    Connections { target: outputs; function onChanged() { if (root.visible) root.fit(); } }
    Connections {
        target: browser
        function onPathChanged() {
            const filterFocused = nameFilterInput.activeFocus
            root.nameFilterOpen = browser.nameFilter.length > 0
            if (filterFocused && !root.nameFilterOpen) listing.forceActiveFocus(Qt.ShortcutFocusReason)
        }
    }
    onCompactChanged: if (!compact) { placesMenu.close(); optionsPopup.close(); }
    onClosing: event => { if (!chooser.closeReady) { event.accepted = false; chooser.cancel(); } }
    Shortcut {
        sequence: "Escape"
        enabled: !root.modalOpen
        onActivated: root.nameFilterOpen ? root.closeNameFilter() : chooser.cancel()
    }
    Shortcut {
        sequence: "Ctrl+F"
        enabled: filterButton.enabled
        onActivated: root.openNameFilter()
    }
    Shortcut {
        sequences: ["Ctrl+L", "Ctrl+Shift+G"]
        enabled: !root.modalOpen
        onActivated: {
            if (root.compact && root.nameFilterOpen) root.closeNameFilter()
            address.forceActiveFocus()
            address.selectAll()
        }
    }
    component PlaceShortcut: Shortcut {
        required property string placeName
        readonly property int placeIndex: browser.places.findIndex(item =>
            item.standard && item.available && item.label === placeName)
        enabled: root.active && !root.modalOpen && !chooser.busy && !browser.busy
                 && !browser.addressPending && placeIndex >= 0
        autoRepeat: false
        onActivated: {
            browser.place(placeIndex)
            listing.forceActiveFocus(Qt.ShortcutFocusReason)
        }
    }
    PlaceShortcut { sequence: "Ctrl+Shift+H"; placeName: "Home" }
    PlaceShortcut { sequence: "Ctrl+Shift+O"; placeName: "Documents" }
    PlaceShortcut { sequence: "Ctrl+Alt+L"; placeName: "Downloads" }
    Shortcut { sequence: "Alt+Up"; enabled: !root.modalOpen; onActivated: browser.up() }
    Shortcut {
        id: navigationBack
        sequences: ["Back", "Ctrl+["]
        enabled: root.active && back.enabled
        autoRepeat: false
        onActivated: back.click()
    }
    TapHandler {
        parent: root.contentItem.parent
        acceptedButtons: Qt.BackButton | Qt.ExtraButton4
        enabled: navigationBack.enabled
        onTapped: navigationBack.activated()
    }
    Shortcut {
        id: navigationForward
        sequences: ["Forward", "Ctrl+]"]
        enabled: root.active && forward.enabled
        autoRepeat: false
        onActivated: forward.click()
    }
    TapHandler {
        parent: root.contentItem.parent
        acceptedButtons: Qt.ForwardButton | Qt.ExtraButton3
        enabled: navigationForward.enabled
        onTapped: navigationForward.activated()
    }
    Shortcut { sequence: "Alt+Left"; enabled: back.enabled; onActivated: back.click() }
    Shortcut { sequence: "Alt+Right"; enabled: forward.enabled; onActivated: forward.click() }
    Shortcut {
        sequences: ["Ctrl+H", "Ctrl+Shift+."]
        enabled: !root.modalOpen && !chooser.busy
        autoRepeat: false
        onActivated: browser.setHidden(!browser.showHidden)
    }
    Shortcut {
        sequences: ["Ctrl+R", "F5"]
        enabled: !root.modalOpen && !chooser.busy
        autoRepeat: false
        onActivated: browser.refresh()
    }
    Shortcut { sequence: "Ctrl+Shift+N"; enabled: !root.modalOpen && chooser.canCreateFolder; onActivated: chooser.prepareFolder() }
    Shortcut {
        sequence: "Ctrl+Space"
        enabled: chooser.multiple && listing.keyboardReady && browser.selectedRow >= 0
        autoRepeat: false
        onActivated: {
            nameJump.clear()
            const before = browser.selectedCount
            chooser.pick(browser.selectedRow, Qt.ControlModifier)
            if (browser.selectedCount !== before)
                selectionNotice.announce(selectionCount.text)
        }
    }
    Connections {
        target: chooser
        function onSelectionRequired() { selectionNotice.announce(qsTr(chooser.message)) }
    }
    Item {
        id: selectionNotice
        anchors.fill: parent
        visible: false
        property int count: -1
        property string message: ""
        readonly property bool current: root.active && !root.modalOpen && !chooser.busy && !browser.busy
                                         && browser.selectedCount === count
        Accessible.role: Accessible.Notification
        Accessible.name: message
        Accessible.focusable: false
        onCurrentChanged: if (!current) {
            delay.stop()
            visible = false
        }
        function announce(text) {
            visible = false
            count = browser.selectedCount
            message = text
            delay.restart()
        }
        Timer {
            id: delay
            // Publish after the row and list selection events.
            interval: 250
            onTriggered: {
                if (!selectionNotice.current) return
                if (browser.has_announcement_listener())
                    selectionCount.Accessible.announce(selectionNotice.message, Accessible.Polite)
                else
                    selectionNotice.visible = true
            }
        }
    }
    Dialog {
        id: newFolder
        title: qsTr("New Folder")
        modal: true; focus: true; anchors.centerIn: parent
        width: Math.min(440, root.width - 24)
        closePolicy: chooser.busy ? Popup.NoAutoClose : Popup.CloseOnEscape
        onAboutToShow: folderName.clear()
        onOpened: folderName.forceActiveFocus()
        onClosed: {
            chooser.dismissFolder()
            listing.forceActiveFocus()
        }
        contentItem: ColumnLayout {
            Label { text: qsTr("Folder name"); color: theme.tokens.colors.text }
            TextField {
                id: folderName
                Layout.fillWidth: true
                readOnly: chooser.busy
                Accessible.name: qsTr("Folder name")
                onAccepted: if (createFolder.enabled) chooser.createFolder(text)
            }
            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: qsTr(chooser.message)
                textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere
                color: theme.tokens.colors.errorStrong
                Accessible.role: Accessible.AlertMessage
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                Button { text: qsTr("Cancel"); enabled: !chooser.busy; onClicked: chooser.dismissFolder() }
                Button {
                    id: createFolder
                    text: qsTr("Create")
                    enabled: !chooser.busy && chooser.validFolderName(folderName.text)
                    onClicked: chooser.createFolder(folderName.text)
                }
            }
        }
    }
    Dialog {
        id: overwrite
        property bool reviewFocusPending: false
        readonly property bool batch: chooser.modeName === "save-files"
        title: batch ? qsTr("Review save locations") : qsTr("Replace the existing file?")
        modal: true; focus: true; anchors.centerIn: Overlay.overlay
        width: Math.min(460, root.width - 24)
        height: Math.min(implicitHeight, root.height - 12)
        standardButtons: Dialog.Yes | Dialog.No
        contentItem: ColumnLayout {
            ScrollView {
                id: reviewDetails
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 0
                Layout.preferredHeight: Math.min(detailColumn.implicitHeight, root.height / (overwrite.batch ? 3 : 2))
                Layout.maximumHeight: Layout.preferredHeight
                contentWidth: availableWidth
                contentHeight: detailColumn.implicitHeight
                rightPadding: 8
                clip: true
                readonly property real topY: contentItem ? contentItem.originY : 0
                readonly property real bottomY: topY + Math.max(0, contentHeight - availableHeight)
                readonly property bool scrollable: availableHeight > 0 && bottomY > topY
                activeFocusOnTab: scrollable
                Accessible.name: overwrite.batch ? qsTr("Destination details") : qsTr("Existing file warning")
                ScrollBar.vertical: ScrollBar {
                    policy: reviewDetails.scrollable ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
                }
                function scrollTo(y) {
                    contentItem.cancelFlick()
                    contentItem.contentY = Math.max(topY, Math.min(y, bottomY))
                }
                Keys.onPressed: event => {
                    if (!scrollable || event.modifiers !== Qt.NoModifier) return
                    switch (event.key) {
                    case Qt.Key_Home: scrollTo(topY); break
                    case Qt.Key_End: scrollTo(bottomY); break
                    case Qt.Key_PageUp: scrollTo(contentItem.contentY - availableHeight); break
                    case Qt.Key_PageDown: scrollTo(contentItem.contentY + availableHeight); break
                    default: return
                    }
                    event.accepted = true
                }
                ColumnLayout {
                    id: detailColumn
                    width: reviewDetails.availableWidth
                    Label {
                        Layout.fillWidth: true
                        text: overwrite.batch ? qsTr("Return these locations to the application? Existing files will be kept.")
                            : qsTr("%1 already exists. The application may replace its contents after you finish choosing.").arg(chooser.fileName)
                        textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: overwrite.batch
                        text: chooser.reviewFolder
                        textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere
                    }
                }
            }
            FocusScope {
                id: reviewScope
                property int currentRow: 0
                visible: overwrite.batch
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 0
                Layout.preferredHeight: Math.min(reviewColumn.implicitHeight, Math.max(60, root.height / 3))
                Layout.maximumHeight: Layout.preferredHeight
                activeFocusOnTab: reviewRepeater.count > 0

                function focusRow(index, reveal) {
                    const target = Math.max(0, Math.min(reviewRepeater.count - 1, index));
                    const row = reviewRepeater.itemAt(target);
                    if (!row) return;
                    currentRow = target;
                    if (reveal) reviewScroll.revealRow(row);
                    row.forceActiveFocus(Qt.TabFocusReason);
                }
                function page(direction) {
                    reviewScroll.scrollTo(reviewScroll.contentItem.contentY + direction * reviewScroll.availableHeight);
                    const top = reviewScroll.contentItem.contentY;
                    for (let index = 0; index < reviewRepeater.count; ++index) {
                        const row = reviewRepeater.itemAt(index);
                        if (row.y >= top || (row.height > reviewScroll.availableHeight && row.y + row.height > top)) {
                            focusRow(index, false);
                            return;
                        }
                    }
                    focusRow(reviewRepeater.count - 1, false);
                }
                function restoreRowFocus() {
                    if (activeFocus) focusRow(currentRow, true);
                }
                onActiveFocusChanged: {
                    if (activeFocus) Qt.callLater(restoreRowFocus);
                }
                function navigate(event) {
                    if (!reviewRepeater.count || event.modifiers !== Qt.NoModifier) return;
                    switch (event.key) {
                    case Qt.Key_Home: focusRow(0, true); break;
                    case Qt.Key_End: focusRow(reviewRepeater.count - 1, true); break;
                    case Qt.Key_Up: focusRow(currentRow - 1, true); break;
                    case Qt.Key_Down: focusRow(currentRow + 1, true); break;
                    case Qt.Key_PageUp: page(-1); break;
                    case Qt.Key_PageDown: page(1); break;
                    default: return;
                    }
                    event.accepted = true;
                }
                Keys.onPressed: event => navigate(event)
                ScrollView {
                    id: reviewScroll
                    anchors.fill: parent
                    onAvailableHeightChanged: Qt.callLater(reviewScope.restoreRowFocus)
                    readonly property real topY: contentItem ? contentItem.originY : 0
                    readonly property real bottomY: topY + Math.max(0, contentHeight - availableHeight)
                    readonly property bool scrollable: availableHeight > 0 && bottomY > topY
                    readonly property real lineHeight: reviewFont.height + reviewColumn.spacing
                    contentWidth: availableWidth; clip: true
                    activeFocusOnTab: false
                    Accessible.role: Accessible.List
                    Accessible.name: qsTr("Proposed save locations")

                    function scrollTo(y) {
                        contentItem.cancelFlick();
                        contentItem.contentY = Math.max(topY, Math.min(bottomY, y));
                    }
                    function revealRow(row) {
                        const top = contentItem.contentY;
                        if (row.y < top || row.height > availableHeight) scrollTo(row.y);
                        else if (row.y + row.height > top + availableHeight) scrollTo(row.y + row.height - availableHeight);
                    }
                    FontMetrics { id: reviewFont; font: root.font }
                    WheelHandler {
                        target: null
                        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                        onWheel: event => {
                            const delta = event.pixelDelta.y
                                || event.angleDelta.y / 120 * Qt.styleHints.wheelScrollLines * reviewScroll.lineHeight;
                            if (!delta) {
                                event.accepted = false;
                                return;
                            }
                            // Apply detents directly so a wheel step can expose the
                            // last name even when it immediately follows a click.
                            reviewScroll.scrollTo(reviewScroll.contentItem.contentY - delta);
                        }
                    }
                    ColumnLayout {
                        id: reviewColumn; width: parent.width
                        Repeater {
                            id: reviewRepeater
                            model: chooser.reviewNames
                            Label {
                                id: reviewItem
                                required property int index
                                required property string modelData
                                Layout.fillWidth: true
                                text: modelData
                                textFormat: Text.PlainText
                                wrapMode: Text.WrapAnywhere
                                focus: index === reviewScope.currentRow
                                Keys.onPressed: event => reviewScope.navigate(event)
                                Accessible.role: Accessible.ListItem
                                Accessible.name: text
                                Accessible.focusable: true
                                background: Rectangle {
                                    visible: reviewItem.activeFocus
                                    color: theme.tokens.colors.selection
                                    border.color: theme.tokens.colors.focus
                                    border.width: 2
                                }
                            }
                        }
                    }
                }
            }
        }
        function focusReview() {
            if (!opened || !reviewFocusPending || reviewScroll.availableHeight <= 0) return;
            reviewFocusPending = false;
            if (reviewScroll.scrollable) reviewScope.focusRow(0, true);
        }
        onAboutToShow: reviewFocusPending = batch
        onOpened: {
            reviewDetails.scrollTo(reviewDetails.topY);
            if (!reviewFocusPending) return;
            reviewScope.currentRow = 0;
            reviewScroll.scrollTo(reviewScroll.topY);
        }
        onAboutToHide: reviewFocusPending = false
        onAccepted: chooser.confirm(true)
        onRejected: chooser.confirm(false)
    }
    Connections {
        target: chooser
        function onChanged() {
            if (chooser.confirming) overwrite.open(); else overwrite.close();
            if (chooser.creatingFolder) newFolder.open(); else newFolder.close();
        }
    }
    component ChoiceCheck: CheckBox {
        id: check
        hoverEnabled: true
        indicator: Rectangle {
            implicitWidth: 16
            implicitHeight: 16
            x: !check.text ? Math.round((check.width - width) / 2)
                : check.mirrored ? check.width - width - check.rightPadding : check.leftPadding
            y: Math.round((check.height - height) / 2)
            radius: 4
            color: check.checked ? (check.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
                : check.down ? theme.tokens.colors.selection : theme.tokens.colors.surface
            border.width: check.visualFocus ? 2 : check.checked ? 0 : 1
            border.color: check.visualFocus ? theme.tokens.colors.focus
                : check.hovered ? theme.tokens.colors.accent : theme.tokens.colors.muted
            Label {
                anchors.centerIn: parent
                visible: check.checked
                text: "✓"
                font.pixelSize: 13
                font.bold: true
                color: theme.tokens.colors.onAccent
            }
        }
    }

    component ChoiceField: ComboBox {
        id: field
        hoverEnabled: true
        leftPadding: mirrored ? 32 : 10
        rightPadding: mirrored ? 10 : 32
        implicitHeight: root.shortLayout ? 24 : 28
        background: Rectangle {
            implicitWidth: 104
            radius: 8
            color: field.down ? theme.tokens.colors.selection
                : field.hovered ? theme.tokens.colors.header : theme.tokens.colors.surface
            border.width: field.visualFocus ? 2 : 1
            border.color: field.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        contentItem: Label {
            text: field.displayText
            textFormat: Text.PlainText
            elide: Text.ElideRight
            verticalAlignment: Text.AlignVCenter
            color: theme.tokens.colors.text
        }
        indicator: Rectangle {
            x: field.mirrored ? 4 : field.width - width - 4
            anchors.verticalCenter: parent.verticalCenter
            implicitWidth: 18
            implicitHeight: 18
            radius: 6
            color: !field.enabled ? theme.tokens.colors.sidebar
                : field.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent
            Repeater {
                model: 2
                Luma.SubmenuChevron {
                    required property int index
                    anchors.centerIn: parent
                    anchors.verticalCenterOffset: index ? 3 : -3
                    rotation: index ? 90 : -90
                    scale: 0.7
                    ink: field.enabled ? theme.tokens.colors.onAccent : theme.tokens.colors.muted
                }
            }
        }
    }
    Popup {
        id: optionsPopup
        anchors.centerIn: Overlay.overlay
        width: Math.min(360, root.width - 20)
        padding: 8
        modal: true
        focus: true
        onOpened: {
            if (filters.enabled && filters.visible) filters.forceActiveFocus()
            else if (choiceRepeater.count) {
                const option = choiceRepeater.itemAt(0)
                if (option) (option.checkControl.visible ? option.checkControl : option.comboControl).forceActiveFocus()
            } else if (allowEditing.visible) allowEditing.forceActiveFocus()
        }
        onClosed: if (optionsButton.visible) optionsButton.forceActiveFocus()
        contentItem: Item { id: popupOptions; implicitHeight: optionsControls.implicitHeight }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.shortLayout ? 3 : root.compact ? 6 : 12
        spacing: root.shortLayout ? 2 : root.compact ? 4 : 8
        enabled: !chooser.creatingFolder
        Label { id: requester; Layout.fillWidth: true; text: qsTr("Requested by %1").arg(chooser.application); textFormat: Text.PlainText; elide: Text.ElideRight; color: theme.tokens.colors.muted }
        Label {
            Layout.fillWidth: true; visible: chooser.modeName === "save-files"
            text: root.shortLayout ? qsTr("Files to save: %1").arg(chooser.fileCount)
                                   : qsTr("Choose a folder for %1 files. Review the file names before returning their locations.").arg(chooser.fileCount)
            textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: theme.tokens.colors.text
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: root.compact ? 4 : 5
            component NavigationButton: ToolButton {
                Layout.preferredHeight: root.shortLayout ? 24 : implicitHeight
            }
            component NavigationIcon: NavigationButton {
                id: control
                required property string glyph
                hoverEnabled: true
                implicitWidth: root.compact ? 22 : 28
                implicitHeight: root.compact ? 24 : 28
                padding: 0
                ToolTip.visible: hovered
                ToolTip.delay: 600
                ToolTip.text: Accessible.name
                contentItem: Item {
                    ToolbarGlyph {
                        anchors.centerIn: parent
                        symbol: control.glyph
                        ink: control.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
                        cutout: theme.tokens.colors.surface
                    }
                }
                background: Rectangle {
                    radius: 7
                    color: control.down ? theme.tokens.colors.selection
                        : control.hovered ? theme.tokens.colors.sidebar : "transparent"
                    border.width: control.visualFocus ? 2 : 0
                    border.color: theme.tokens.colors.focus
                }
            }
            NavigationIcon {
                id: back
                glyph: "back"; Accessible.name: qsTr("Back")
                visible: !root.compactFilter
                enabled: !root.modalOpen && !chooser.busy && browser.canBack
                onClicked: { browser.back(); listing.forceActiveFocus(); }
            }
            NavigationIcon {
                id: forward
                glyph: "forward"; Accessible.name: qsTr("Forward")
                visible: !root.compactFilter
                enabled: !root.modalOpen && !chooser.busy && browser.canForward
                onClicked: { browser.forward(); listing.forceActiveFocus(); }
            }
            NavigationIcon { id: up; visible: !root.compactFilter; glyph: "parent"; Accessible.name: qsTr("Parent folder"); onClicked: browser.up() }
            Item {
                id: addressSlot
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                implicitHeight: root.shortLayout ? 24 : root.compactFilter ? nameFilterInput.implicitHeight : address.implicitHeight
                FolderAddress {
                    id: address
                    anchors.fill: parent
                    visible: !root.compactFilter
                    fileBrowser: browser
                    leftPadding: 9
                    rightPadding: 9
                    background: Rectangle {
                        implicitHeight: root.compact ? 24 : 28
                        radius: 8
                        color: theme.tokens.colors.surface
                        border.width: address.activeFocus ? 2 : 1
                        border.color: address.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                    }
                    onSubmitted: listing.forceActiveFocus()
                }
            }
            NavigationIcon { id: refresh; visible: !root.compactFilter; glyph: "refresh"; Accessible.name: qsTr("Refresh"); onClicked: browser.refresh() }
            NavigationIcon {
                id: filterButton
                glyph: root.nameFilterOpen ? "clear" : "search"
                Accessible.name: root.nameFilterOpen ? qsTr("Clear name filter") : qsTr("Filter folder names")
                enabled: !root.modalOpen && !chooser.busy && !browser.busy
                onClicked: root.nameFilterOpen ? root.closeNameFilter() : root.openNameFilter()
            }
            NavigationButton {
                id: placesButton
                visible: root.compact
                text: qsTr("Places")
                enabled: !chooser.busy && !browser.busy
                onClicked: placesMenu.open()
                Menu {
                    id: placesMenu
                    y: placesButton.height
                    Instantiator {
                        model: browser.places
                        onObjectAdded: (index, item) => placesMenu.insertItem(index, item)
                        onObjectRemoved: (index, item) => placesMenu.removeItem(item)
                        delegate: MenuItem {
                            required property int index
                            required property var modelData
                            text: modelData.standard ? qsTranslate("Files", modelData.label) : modelData.label
                            enabled: modelData.available
                            onTriggered: { browser.place(index); Qt.callLater(listing.forceActiveFocus) }
                        }
                    }
                }
            }
            NavigationButton {
                id: optionsButton
                visible: root.compact && root.hasOptions
                text: qsTr("Options…")
                highlighted: chooser.allowEditing
                Accessible.description: chooser.allowEditing ? qsTr("Editing is allowed for the selected files.") : ""
                onClicked: optionsPopup.open()
            }
        }
        Item {
            id: nameFilterRow
            visible: root.nameFilterOpen && !root.compact
            Layout.fillWidth: true
            Layout.preferredHeight: nameFilterInput.implicitHeight
            TextField {
                id: nameFilterInput
                parent: root.compact ? addressSlot : nameFilterRow
                anchors.fill: parent
                visible: root.nameFilterOpen
                placeholderText: qsTr("Filter folder names")
                Accessible.name: placeholderText
                maximumLength: 256
                selectByMouse: true
                text: browser.nameFilter
                onTextEdited: browser.setNameFilter(text)
                onAccepted: if (listing.count) listing.forceActiveFocus(Qt.TabFocusReason)
            }
        }
        RowLayout {
            Layout.fillWidth: true; Layout.fillHeight: true
            ListView {
                id: places; visible: !root.compact; Layout.preferredWidth: root.width < 650 ? 120 : 160; Layout.fillHeight: true; clip: true
                model: browser.places
                delegate: ItemDelegate {
                    id: place
                    required property int index
                    required property var modelData
                    width: ListView.view.width
                    height: listing.rowHeight
                    enabled: modelData.available
                    hoverEnabled: true
                    highlighted: browser.path === modelData.path
                    Accessible.name: modelData.standard ? qsTranslate("Files", modelData.label) : modelData.label
                    onClicked: { browser.place(index); listing.forceActiveFocus(); }
                    background: Rectangle {
                        radius: 6
                        color: place.highlighted ? theme.tokens.colors.selection
                            : place.hovered ? theme.tokens.colors.sidebar : "transparent"
                        border.width: place.visualFocus ? 2 : 0
                        border.color: theme.tokens.colors.focus
                    }
                    contentItem: Label {
                        leftPadding: 23
                        verticalAlignment: Text.AlignVCenter
                        text: place.modelData.standard ? qsTranslate("Files", place.modelData.label) : place.modelData.label
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: place.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
                        PlaceSymbol {
                            anchors.verticalCenter: parent.verticalCenter
                            location: place.modelData.mount ? "Filesystem"
                                : place.modelData.standard ? place.modelData.label : "Folder"
                            ink: place.enabled ? theme.tokens.colors.accent : theme.tokens.colors.disabled
                        }
                    }
                }
            }
            Rectangle {
                Layout.fillWidth: true; Layout.fillHeight: true; color: theme.tokens.colors.panel
                ListView {
                    id: listing
                    TapHandler {
                        enabled: listing.interactionAllowed
                        onTapped: listing.forceActiveFocus(Qt.MouseFocusReason)
                    }
                    Luma.PixelScroll {
                        view: listing
                        enabled: !root.modalOpen && bottom > listing.originY
                        reduceMotion: theme.reduceMotion
                    }
                    anchors.fill: parent
                    clip: true
                    focus: true
                    activeFocusOnTab: true
                    model: browser
                    currentIndex: browser.selectedRow
                    readonly property int rowHeight: root.shortLayout ? 20 : root.compact ? 28 : 30
                    function navigateRows(distance, modifiers) {
                        const before = browser.selectedRow
                        chooser.stepSelection(distance, modifiers)
                        if (before >= 0 && browser.selectedRow === before)
                            positionViewAtIndex(before, ListView.Contain)
                    }
                    Accessible.role: Accessible.List
                    Accessible.name: qsTr("Files in this folder")
                    readonly property bool _lumaReportsAccessibleSelection: true
                    readonly property bool interactionAllowed: root.active && !root.modalOpen
                    readonly property bool keyboardReady: interactionAllowed && activeFocus && !browser.busy && !chooser.busy
                    boundsBehavior: Flickable.StopAtBounds
                    onCurrentIndexChanged: if (currentIndex >= 0) positionViewAtIndex(currentIndex, ListView.Contain)
                    onHeightChanged: Qt.callLater(revealSelection)
                    function revealSelection() {
                        if (currentIndex >= 0 && height > 0) {
                            forceLayout();
                            positionViewAtIndex(currentIndex, ListView.Contain);
                        }
                    }
                    Luma.NameJump {
                        id: nameJump
                        available: listing.keyboardReady
                        modelGeneration: browser.generation
                        pick: (prefix, includeCurrent) => chooser.pickNamePrefix(prefix, includeCurrent)
                    }
                    FileSelectionEvents {
                        id: selectionEvents
                        fileBrowser: listing.model
                        view: listing
                        publishAllowed: listing.interactionAllowed
                    }
                    Keys.onDownPressed: event => { nameJump.clear(); listing.navigateRows(1, event.modifiers); event.accepted = true; }
                    Keys.onUpPressed: event => { nameJump.clear(); listing.navigateRows(-1, event.modifiers); event.accepted = true; }
                    Keys.onPressed: event => {
                        if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                            if (!event.isAutoRepeat)
                                chooser.activate(browser.selectedRow, true);
                            event.accepted = true;
                        }
                        else if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                            listing.navigateRows(event.key === Qt.Key_Home ? -count : count, event.modifiers)
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown) {
                            const rowsPerPage = Math.max(1, Math.floor(height / rowHeight))
                            listing.navigateRows(event.key === Qt.Key_PageUp ? -rowsPerPage : rowsPerPage,
                                                 event.modifiers)
                            event.accepted = true
                        }
                        else if (event.key === Qt.Key_A && (event.modifiers & Qt.ControlModifier) && chooser.multiple) { chooser.selectAll(); event.accepted = true; }
                        else if (nameJump.handleKey(event)) { event.accepted = true; return; }
                        else event.accepted = false;
                        nameJump.clear()
                    }
                    delegate: Rectangle {
                        id: row
                        required property int index; required property var entryInfo
                        required property bool entrySelected
                        property bool selectionEventsReady: false
                        width: ListView.view.width; height: listing.rowHeight
                        color: entrySelected ? theme.tokens.colors.selection : theme.tokens.colors.transparent
                        border.width: listing.activeFocus && listing.currentIndex === index ? 2 : 0; border.color: theme.tokens.colors.focus
                        radius: theme.highContrast ? 0 : 6
                        Image {
                            id: fileSymbol
                            anchors.left: parent.left
                            anchors.leftMargin: 8
                            anchors.verticalCenter: parent.verticalCenter
                            width: root.shortLayout ? 16 : 20
                            height: width
                            source: row.entryInfo.directory ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                            mipmap: true
                            Accessible.ignored: true
                        }
                        Label {
                            anchors.left: fileSymbol.right
                            anchors.leftMargin: 6
                            anchors.right: parent.right
                            anchors.rightMargin: 12
                            anchors.verticalCenter: parent.verticalCenter
                            text: row.entryInfo.name
                            textFormat: Text.PlainText
                            elide: Text.ElideMiddle
                            color: theme.tokens.colors.text
                            Accessible.ignored: true
                        }
                        MouseArea {
                            anchors.fill: parent
                            onClicked: mouse => { nameJump.clear(); listing.forceActiveFocus(); chooser.pick(row.index, mouse.modifiers); }
                            onDoubleClicked: chooser.activate(row.index, false)
                        }
                        Accessible.role: Accessible.ListItem
                        Accessible.name: entryInfo.name
                        Accessible.description: entryInfo.directory ? qsTr("Folder") : ""
                        Accessible.focusable: true
                        Accessible.selectable: true
                        Accessible.selected: entrySelected
                        Accessible.onSelectedChanged: if (selectionEventsReady && listing.interactionAllowed)
                            selectionEvents.queue(row, entrySelected)
                        Accessible.onPressAction: {
                            if (listing.interactionAllowed && !chooser.busy && !browser.busy) {
                                nameJump.clear()
                                chooser.pick(row.index, 0);
                                listing.forceActiveFocus();
                            }
                        }
                        Component.onCompleted: selectionEventsReady = true
                    }
                    ScrollBar.vertical: ScrollBar {}
                }
                Luma.ActivityIndicator {
                    anchors.centerIn: parent
                    busy: browser.busy
                    reduceMotion: theme.reduceMotion
                }
                Label {
                    id: noNameMatches
                    anchors.centerIn: parent
                    visible: root.nameFilterOpen && browser.nameFilter.length > 0 && !browser.busy && !listing.count
                    text: qsTr("No matching names")
                    color: theme.tokens.colors.muted
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true; visible: chooser.modeName === "save"
            Label { text: qsTr("File name"); color: theme.tokens.colors.text }
            TextField { id: filename; Layout.fillWidth: true; Layout.preferredHeight: root.shortLayout ? 24 : implicitHeight; text: chooser.fileName; selectByMouse: true; Accessible.name: qsTr("Save file name"); onTextEdited: chooser.setFileName(text); onAccepted: chooser.accept(false) }
        }
        Item {
            id: inlineOptions
            visible: !root.compact && root.hasOptions
            Layout.fillWidth: true
            Layout.preferredHeight: optionsControls.implicitHeight
        }
        ColumnLayout {
            id: optionsControls
            parent: root.compact ? popupOptions : inlineOptions
            anchors.fill: parent
            spacing: 8
            ChoiceCheck {
                id: allowEditing
                visible: chooser.canAllowEditing
                enabled: !chooser.busy
                Layout.fillWidth: true
                text: qsTr("Allow editing")
                Accessible.description: qsTr("Allow the requesting application to modify the selected files.")
                checked: chooser.allowEditing
                onToggled: chooser.setAllowEditing(checked)
            }
            ChoiceField {
                id: filters; visible: count > 0; enabled: count > 1; Layout.fillWidth: true; model: chooser.filterNames; currentIndex: chooser.filterIndex; onActivated: chooser.setFilter(currentIndex); Accessible.name: qsTr("File type filter")
                delegate: ItemDelegate { required property string modelData; width: filters.width; contentItem: Label { text: modelData; textFormat: Text.PlainText; elide: Text.ElideRight } }
            }
            ScrollView {
                id: choiceScroll
                visible: choiceRepeater.count > 0
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(choiceColumn.implicitHeight, root.height / 4)
                contentWidth: availableWidth; clip: true
                ColumnLayout {
                    id: choiceColumn; width: choiceScroll.availableWidth
                    Repeater {
                        id: choiceRepeater
                        model: chooser.choiceOptions
                        delegate: RowLayout {
                            required property var modelData
                            property alias checkControl: choiceCheck
                            property alias comboControl: choiceCombo
                            Layout.fillWidth: true
                            Label { text: modelData.label; textFormat: Text.PlainText; color: theme.tokens.colors.text; Layout.fillWidth: true; elide: Text.ElideRight }
                            ChoiceCheck { id: choiceCheck; visible: modelData.options.length === 0; checked: modelData.selected === "true"; onToggled: chooser.setChoice(modelData.id, checked ? "true" : "false"); Accessible.name: modelData.label }
                            ChoiceField {
                                id: choiceCombo; visible: modelData.options.length > 0; model: modelData.options; textRole: "label"; valueRole: "id"; Component.onCompleted: currentIndex = indexOfValue(modelData.selected); onActivated: chooser.setChoice(modelData.id, currentValue); Accessible.name: modelData.label
                                delegate: ItemDelegate { required property var modelData; width: choiceCombo.width; contentItem: Label { text: modelData.label; textFormat: Text.PlainText; elide: Text.ElideRight } }
                            }
                        }
                    }
                }
            }
        }
        Label { visible: text.length > 0; Layout.fillWidth: true; text: (chooser.creatingFolder ? "" : qsTr(chooser.message)) || browser.error; textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: theme.tokens.colors.muted }
        RowLayout {
            Layout.fillWidth: true
            spacing: root.compact ? 4 : 5
            component FooterButton: Button {
                id: action
                property bool primary: false
                hoverEnabled: true
                horizontalPadding: root.compact ? (currentFolder.visible ? 5 : 6) : 14
                background: Rectangle {
                    implicitWidth: root.compact ? 0 : 80
                    implicitHeight: 28
                    radius: height / 2
                    color: action.primary && action.enabled
                        ? (action.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
                        : action.down ? theme.tokens.colors.selection
                        : action.hovered ? theme.tokens.colors.header : theme.tokens.colors.surface
                    border.width: action.visualFocus ? 2 : action.primary && action.enabled && !theme.highContrast ? 0 : 1
                    border.color: action.visualFocus
                        ? (action.primary ? theme.tokens.colors.focusContrast : theme.tokens.colors.focus)
                        : theme.tokens.colors.border
                }
                Layout.preferredWidth: root.compact ? contentItem.implicitWidth + leftPadding + rightPadding : implicitWidth
                Layout.preferredHeight: root.shortLayout ? 24 : root.compact ? 28 : implicitHeight
            }
            FooterButton {
                id: newFolderButton
                visible: chooser.modeName !== "open"
                text: root.compact ? qsTr("New…") : qsTr("New Folder…")
                Accessible.name: qsTr("New Folder…")
                enabled: chooser.canCreateFolder
                onClicked: chooser.prepareFolder()
            }
            Label { id: selectionCount; visible: !root.compact || chooser.multiple; Layout.fillWidth: true; text: qsTr("%1 selected").arg(browser.selectedCount); color: theme.tokens.colors.muted }
            Item { visible: !selectionCount.visible; Layout.fillWidth: true }
            FooterButton { id: currentFolder; visible: chooser.modeName === "directory" || chooser.modeName === "save-files"; text: qsTr("Use this folder"); enabled: !chooser.busy && !browser.busy; onClicked: chooser.accept(true) }
            FooterButton { id: cancel; text: qsTr("Cancel"); onClicked: chooser.cancel() }
            FooterButton {
                id: accept
                primary: true
                Layout.maximumWidth: root.compact ? 120 : Infinity
                enabled: !root.modalOpen && !chooser.busy && !browser.busy
                Accessible.name: chooser.acceptLabel
                Accessible.description: chooser.allowEditing ? qsTr("The app will be allowed to edit the selected files.") : ""
                contentItem: Label {
                    text: chooser.acceptStyledLabel
                    textFormat: Text.StyledText
                    font: accept.font
                    color: accept.enabled ? theme.tokens.colors.onAccent : theme.tokens.colors.disabled
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                    elide: Text.ElideRight
                    Accessible.ignored: true
                }
                onClicked: chooser.accept(false)
                Shortcut {
                    sequence: chooser.acceptShortcut
                    enabled: accept.enabled
                    autoRepeat: false
                    onActivated: accept.click()
                }
            }
        }
    }
    // Publish geometry after layout polish and the actual frame. A popup's
    // visible flag can precede text wrapping and the resulting button layout.
    onFrameSwapped: {
        // The popup can open before its text has been laid out.
        overwrite.focusReview();
        if (chooser.diagnostics) {
            function box(item) { let p = item.mapToItem(root.contentItem, 0, 0); return {x:p.x + root.contentItem.x,y:p.y + root.contentItem.y,width:item.width,height:item.height,enabled:item.enabled && item.visible,focused:item.activeFocus}; }
            let rows = [];
            for (let item of listing.contentItem.children) if (item.entryInfo !== undefined) rows.push({index:item.index,name:item.entryInfo.name,geometry:box(item)});
            let controls = {};
            for (let i = 0; i < choiceRepeater.count; ++i) { let item = choiceRepeater.itemAt(i); controls[item.modelData.id] = box(item.modelData.options.length ? item.comboControl : item.checkControl); }
            let review = [];
            for (let i = 0; i < reviewRepeater.count; ++i) { let item = reviewRepeater.itemAt(i); review.push({text:item.text,textFormat:item.textFormat,geometry:box(item)}); }
            chooser.recordUi({chrome:chrome.diagnostics(),resizeFrame:chrome.resizeFrame.diagnostics(),visible:root.visible,width:root.width,height:root.height,path:browser.path,generation:browser.generation,busy:browser.busy,choiceControls:controls,reviewLabels:review,review:box(reviewScroll),reviewFocused:reviewScope.activeFocus,reviewFocusPending:overwrite.reviewFocusPending,
                active:root.active,showHidden:browser.showHidden,addressFocused:address.activeFocus,address:box(address),addressText:address.text,filename:box(filename),accept:box(accept),cancel:box(cancel),currentFolder:box(currentFolder),filter:box(filters),listing:box(listing),listingFocused:listing.activeFocus,
                back:box(back),forward:box(forward),places:box(placesButton),placesOpen:placesMenu.opened,options:box(optionsButton),optionsOpen:optionsPopup.opened,filterPopupOpen:filters.popup.opened,filterHighlighted:filters.highlightedIndex,
                allowEditing:box(allowEditing),editingAllowed:allowEditing.checked,
                requester:box(requester),listingRowHeight:listing.rowHeight,nameFilterButton:box(filterButton),nameFilterInput:box(nameFilterInput),nameFilterText:browser.nameFilter,noNameMatches:noNameMatches.visible,
                overwriteVisible:overwrite.visible,overwriteReady:overwrite.opened,overwriteYes:box(overwrite.standardButton(Dialog.Yes)),overwriteNo:box(overwrite.standardButton(Dialog.No)),
                reviewDetails:box(reviewDetails),reviewDetailsOffset:reviewDetails.contentItem.contentY - reviewDetails.topY,reviewDetailsRange:reviewDetails.bottomY - reviewDetails.topY,
                newFolder:box(newFolderButton),newFolderOpen:newFolder.visible,folderName:box(folderName),createFolder:box(createFolder),rows:rows});
        }
    }
}
