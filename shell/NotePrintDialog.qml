pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: panel
    required property var appearance
    required property var document
    required property var editorItem
    required property var workArea
    required property bool saving
    signal saveRequested()
    signal dismissed()
    readonly property var colors: panel.appearance.tokens.colors
    readonly property bool compact: width < 520
    readonly property bool shortPanel: height < 360
    readonly property bool canNavigate: visible && !saving
    readonly property bool ready: pages > 0 && sheet.status === Image.Ready
    property int pages: 0
    property int page: 0
    property string paper: "A4"
    property string error: ""
    property bool enlarged: false
    property bool singlePage: false

    objectName: "notePrint"
    title: qsTr("Print")
    flags: Qt.Dialog
    modality: Qt.WindowModal
    width: Math.min(752, workArea?.width || 752)
    height: Math.min(604, workArea?.height || 604)
    minimumWidth: Math.min(276, workArea?.width || 276)
    minimumHeight: Math.min(250, workArea?.height || 250)
    palette: Luma.ControlPalette { appearance: panel.appearance }
    color: "transparent"
    background: Rectangle {
        radius: panel.appearance.tokens.radius.panel
        color: panel.colors.window
        border.color: panel.colors.border
    }

    function open() {
        prepare("A4")
        show()
        resume()
    }

    function resume() {
        requestActivate()
        if (save.enabled) save.forceActiveFocus()
        else cancel.forceActiveFocus()
    }

    function dismiss() {
        if (!canNavigate) return
        hide()
        sheet.source = ""
        document.printPreview.clear()
        dismissed()
    }

    onClosing: event => {
        event.accepted = false
        dismiss()
    }

    function prepare(size) {
        paper = size
        sheet.source = ""
        const result = document.printPreview.prepare(editorItem.text, paper)
        pages = result.pages || 0
        if (pages < 2) singlePage = false
        error = result.error ? qsTranslate("NoteDocument", result.error) : ""
        if (pages > 0) showPage(Math.min(page, pages - 1))
    }

    function showPage(index) {
        if (index < 0 || index >= pages) return
        page = index
        sheet.source = document.printPreview.pageImage(index)
        viewport.showText()
    }

    // Wait for the image and scroll extents to follow the zoom change.
    onEnlargedChanged: Qt.callLater(viewport.showText)

    Shortcut {
        sequences: ["Escape", "Ctrl+W", "Meta+W"]
        enabled: panel.canNavigate
        autoRepeat: false
        onActivated: panel.dismiss()
    }
    Shortcut {
        sequences: ["Return", "Enter"]
        enabled: panel.canNavigate
        autoRepeat: false
        onActivated: {
            const button = panel.activeFocusItem as Button
            if (button && (button.visualFocus || (button === cancel && !save.enabled)))
                button.click()
            else if (save.enabled)
                save.click()
        }
    }
    Shortcut {
        sequences: ["Right", "PgDown"]
        enabled: panel.canNavigate
        onActivated: panel.showPage(panel.page + 1)
    }
    Shortcut {
        sequences: ["Left", "PgUp"]
        enabled: panel.canNavigate
        onActivated: panel.showPage(panel.page - 1)
    }
    Shortcut {
        sequences: ["Ctrl+=", "Ctrl++", "Meta+=", "Meta++"]
        enabled: panel.canNavigate && panel.ready
        onActivated: panel.enlarged = true
    }
    Shortcut {
        sequences: ["Ctrl+0", "Meta+0", "Ctrl+-", "Meta+-"]
        enabled: panel.canNavigate
        onActivated: panel.enlarged = false
    }
    component ScrollShortcut: Shortcut {
        enabled: panel.canNavigate && panel.enlarged && panel.ready
    }
    ScrollShortcut { sequence: "Up"; onActivated: viewport.pan(0, -40) }
    ScrollShortcut { sequence: "Down"; onActivated: viewport.pan(0, 40) }
    ScrollShortcut { sequence: "Shift+Left"; onActivated: viewport.pan(-40, 0) }
    ScrollShortcut { sequence: "Shift+Right"; onActivated: viewport.pan(40, 0) }
    ScrollShortcut { sequence: "Home"; onActivated: viewport.showText() }
    ScrollShortcut { sequence: "End"; onActivated: viewport.showText(true) }

    component PrintButton: Luma.ActionButton {
        appearance: panel.appearance
        Layout.preferredHeight: 30
        focusPolicy: Qt.StrongFocus
    }
    component ViewButton: PrintButton {
        id: tool
        required property string symbol
        Layout.preferredWidth: 32
        Accessible.name: text
        ToolTip.visible: hovered && panel.active
        ToolTip.text: text
        ToolTip.delay: 450
        contentItem: Item {
            PanelSymbol {
                anchors.centerIn: parent
                glyph: tool.symbol
                ink: tool.enabled ? panel.colors.text : panel.colors.disabled
            }
        }
    }
    component ChoiceButton: PrintButton {
        id: size
        required property string groupName
        required property bool selected
        Layout.fillWidth: true
        Layout.minimumWidth: 0
        Layout.preferredWidth: 112
        highlighted: selected
        Accessible.role: Accessible.RadioButton
        Accessible.checkable: true
        Accessible.checked: highlighted
        Accessible.name: groupName + " · " + text
        background: Rectangle {
            radius: panel.appearance.tokens.radius.small
            border.width: size.highlighted || size.visualFocus ? 2 : 1
            border.color: size.visualFocus ? panel.colors.focus
                : size.highlighted ? panel.colors.accent : panel.colors.border
            color: size.down || size.highlighted ? panel.colors.selection
                : size.hovered ? panel.colors.header : panel.colors.surface
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: panel.compact || panel.shortPanel ? 10 : 18
        spacing: panel.shortPanel ? 5 : 14
        RowLayout {
            visible: !panel.shortPanel
            Layout.fillWidth: true
            spacing: 10
            Label {
                text: panel.title
                font.pixelSize: panel.appearance.tokens.font.subtitle
                font.weight: Font.DemiBold
                color: panel.colors.text
            }
            Label {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                text: panel.document.hasFile ? panel.document.name : qsTr("Untitled")
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                color: panel.colors.muted
            }
        }
        GridLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 0
            columns: panel.compact ? 1 : 2
            columnSpacing: 18
            rowSpacing: 8
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumWidth: 0
                Layout.minimumHeight: 0
                spacing: 8
                Rectangle {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumHeight: 0
                    color: panel.colors.sidebar
                    radius: panel.appearance.tokens.radius.control
                    border.color: panel.colors.border
                    Flickable {
                        id: viewport
                        objectName: "notePrintViewport"
                        anchors.fill: parent
                        anchors.margins: 5
                        clip: true
                        contentWidth: Math.max(width, sheet.width + 12)
                        contentHeight: Math.max(height, sheet.height + 12)
                        boundsBehavior: Flickable.StopAtBounds
                        function pan(dx, dy) {
                            cancelFlick()
                            contentX = Math.max(0, Math.min(contentX + dx, contentWidth - width))
                            contentY = Math.max(0, Math.min(contentY + dy, contentHeight - height))
                        }
                        function showText(bottom = false) {
                            // Skip most of the blank paper margin, even on small screens.
                            const inset = panel.enlarged ? Math.floor(sheet.width * 0.075) : 0
                            const y = bottom ? contentHeight - height - inset : inset
                            pan(inset - contentX, y - contentY)
                        }
                        ScrollBar.vertical: ScrollBar {}
                        ScrollBar.horizontal: ScrollBar {}
                        Image {
                            id: sheet
                            objectName: "notePrintPage"
                            readonly property real ratio: panel.paper === "A4" ? 210 / 297 : 8.5 / 11
                            readonly property real fit: Math.max(1, Math.min(viewport.width - 12,
                                (viewport.height - 12) * ratio))
                            width: Math.floor(panel.enlarged ? Math.max(fit, 768) : fit)
                            height: Math.round(width / ratio)
                            x: (viewport.contentWidth - width) / 2
                            y: (viewport.contentHeight - height) / 2
                            visible: panel.ready
                            cache: false
                            asynchronous: false
                            sourceSize.width: width
                            smooth: true
                            fillMode: Image.PreserveAspectFit
                            Accessible.role: Accessible.Graphic
                            Accessible.name: counter.text
                            TapHandler {
                                onDoubleTapped: panel.enlarged = !panel.enlarged
                            }
                        }
                    }
                    Label {
                        anchors.fill: parent
                        anchors.margins: 10
                        visible: !panel.ready
                        color: panel.colors.errorStrong
                        text: panel.error || qsTr("Preview unavailable.")
                        wrapMode: Text.Wrap
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        Accessible.role: Accessible.AlertMessage
                    }
                }
                RowLayout {
                    visible: panel.ready
                    Layout.fillWidth: true
                    spacing: 5
                    Item { Layout.fillWidth: true }
                    ViewButton {
                        symbol: "back"
                        text: qsTr("Previous page")
                        enabled: panel.page > 0
                        onClicked: panel.showPage(panel.page - 1)
                    }
                    Label {
                        id: counter
                        objectName: "notePrintCounter"
                        Layout.preferredWidth: Math.max(106, implicitWidth + 8)
                        Layout.minimumWidth: 0
                        horizontalAlignment: Text.AlignHCenter
                        text: qsTr("Page %1 of %2").arg(panel.page + 1).arg(panel.pages)
                        color: panel.colors.text
                    }
                    ViewButton {
                        symbol: "disclosure"
                        text: qsTr("Next page")
                        enabled: panel.page + 1 < panel.pages
                        onClicked: panel.showPage(panel.page + 1)
                    }
                    Item { Layout.fillWidth: true }
                    ViewButton {
                        symbol: panel.enlarged ? "zoom_out" : "zoom_in"
                        text: panel.enlarged ? qsTr("Fit page") : qsTr("Zoom in")
                        onClicked: panel.enlarged = !panel.enlarged
                    }
                }
            }
            ColumnLayout {
                Layout.preferredWidth: panel.compact ? -1 : 248
                Layout.fillWidth: panel.compact
                Layout.alignment: Qt.AlignTop
                spacing: panel.shortPanel ? 5 : 10
                Label {
                    visible: !panel.compact
                    text: qsTr("Save as PDF")
                    font.weight: Font.DemiBold
                    font.pixelSize: panel.appearance.tokens.font.label
                    color: panel.colors.text
                }
                Label {
                    visible: !panel.compact && !panel.shortPanel
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: qsTr("Save a copy without changing the original note.")
                    color: panel.colors.muted
                    wrapMode: Text.Wrap
                }
                Rectangle {
                    visible: !panel.compact
                    Layout.fillWidth: true
                    implicitHeight: 1
                    color: panel.colors.border
                }
                Label {
                    visible: !panel.compact
                    text: qsTr("Paper size")
                    font.weight: Font.Medium
                    color: panel.colors.text
                }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 6
                    ChoiceButton {
                        objectName: "notePrintA4"
                        groupName: qsTr("Paper size")
                        selected: panel.paper === "A4"
                        text: "A4"
                        onClicked: if (!selected) panel.prepare("A4")
                    }
                    ChoiceButton {
                        objectName: "notePrintLetter"
                        groupName: qsTr("Paper size")
                        selected: panel.paper === "Letter"
                        text: qsTr("US Letter")
                        onClicked: if (!selected) panel.prepare("Letter")
                    }
                }
                Label {
                    visible: !panel.compact && !panel.shortPanel
                    text: panel.paper === "A4" ? qsTr("210 × 297 mm") : qsTr("8.5 × 11 in")
                    color: panel.colors.muted
                    font.pixelSize: panel.appearance.tokens.font.small
                }
                Label {
                    visible: panel.pages > 1 && !panel.compact
                    Layout.topMargin: panel.shortPanel ? 0 : 8
                    text: qsTr("Pages")
                    font.weight: Font.Medium
                    color: panel.colors.text
                }
                RowLayout {
                    visible: panel.pages > 1
                    Layout.fillWidth: true
                    spacing: 6
                    ChoiceButton {
                        objectName: "notePrintAll"
                        groupName: qsTr("Pages")
                        selected: !panel.singlePage
                        text: qsTr("All pages")
                        onClicked: panel.singlePage = false
                    }
                    ChoiceButton {
                        objectName: "notePrintCurrent"
                        groupName: qsTr("Pages")
                        selected: panel.singlePage
                        text: qsTr("Page %1 only").arg(panel.page + 1)
                        onClicked: panel.singlePage = true
                    }
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Item { Layout.fillWidth: true }
            PrintButton {
                id: cancel
                objectName: "notePrintCancel"
                text: qsTr("Cancel")
                Layout.preferredWidth: 84
                onClicked: panel.dismiss()
            }
            PrintButton {
                id: save
                objectName: "notePrintSave"
                text: qsTr("Save as PDF…")
                Layout.preferredWidth: Math.max(implicitWidth + 14, 120)
                primary: true
                enabled: panel.ready && !panel.saving
                onClicked: {
                    if (panel.document.printPreview.selectOutput(panel.singlePage ? panel.page : -1)) {
                        panel.saveRequested()
                    } else {
                        sheet.source = ""
                        panel.error = qsTr("Preview unavailable.")
                    }
                }
            }
        }
    }
}
