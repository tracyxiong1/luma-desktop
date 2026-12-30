import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

FileTaskDialog {
    component PreviewButton: Button {
        hoverEnabled: true
        background: Rectangle {
            implicitWidth: 64
            implicitHeight: previewDialog.hostWindow.height < 240 ? 22 : 26
            radius: height / 2
            color: parent.down ? theme.tokens.colors.selection
                : parent.hovered && parent.enabled ? theme.tokens.colors.sidebar : theme.tokens.colors.surface
            border.width: parent.visualFocus ? 2 : 1
            border.color: parent.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
    }
    component PreviewArrow: Item {
        required property string symbol
        ToolbarGlyph {
            anchors.centerIn: parent
            symbol: parent.symbol
            ink: enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
            cutout: theme.tokens.colors.surface
        }
    }
    id: previewDialog
    function moveHistory(backwards) { previewImageScroll.moveHistory(backwards) }
    function diagnostics(box, rotatedBox) {
        return {
            previewVisible: previewDialog.visible, previewOpened: previewDialog.opened, previewTextLength: previewText.text.length, previewTextPrefix: previewDialog.textFind ? previewText.text.slice(0,512) : "", previewReadOnly: previewText.readOnly, previewTextFormat: previewText.textFormat,
            previewPdfPageText: box(previewPdfPageText), previewPdfCopyText: box(previewPdfCopyText),
            previewPdfRecognize: previewPdfRecognize.visible ? box(previewPdfRecognize) : ({}),
            previewPdfTextRecognized: previewDialog.pdfPageTextView.recognized,
            previewPdfPageTextOpen: previewDialog.pdfPageTextOpen,
            previewPdfPageTextMessage: previewDialog.pdfPageTextView.message,
            previewImageStatus: previewImage.status, previewZoom: previewDialog.zoom, previewZoomIn: box(previewZoomIn), previewFit: box(previewFit),
            previewImageScroll: {x: previewImageScroll.contentX, y: previewImageScroll.contentY,
                width: previewImageScroll.contentWidth, height: previewImageScroll.contentHeight, moving: previewImageScroll.moving,
                pointerPannable: previewImageScroll.pointerPannable, pointerPanning: previewPointerPan.panning},
            previewImagePainted: {width:previewImage.paintedWidth,height:previewImage.paintedHeight}, previewImageSize: {width: previewImage.sourceSize.width,height: previewImage.sourceSize.height}, previewViewport: box(previewViewport),
            previewRotate: box(previewRotate), previewPdfRotation: previewImage.rotation,
            previewPdfFit: box(previewPdfFit), previewPdfFitMode: previewDialog.pdfFitMode, previewPdfFitsWidth: previewDialog.fitPdfWidth,
            previewContents: box(previewContents), previewOutlineOpen: previewDialog.outlineOpen,
            previewOutline: box(pdfOutline), previewOutlineIndex: pdfOutline.currentIndex,
            previewOutlineEntry: pdfOutline.currentItem ? box(pdfOutline.currentItem) : ({}), previewOutlineStatus: outlineNotice.text,
            previewPosition: previewPosition.visible ? previewPosition.text : "",
            previewNext: box(previewNext), previewPrevious: box(previewPrevious), previewPageNext: box(previewPageNext), previewPagePrevious: box(previewPagePrevious), previewRetry: box(previewRetry), previewCopyImage: box(previewCopyImage), previewAnimation: previewAnimation.visible ? box(previewAnimation) : ({}), previewClose: box(previewDialog.standardButton(Dialog.Close)),
            previewPageNumber: box(previewPageNumber), previewPageNumberVisible: previewPageNumber.visible,
            previewPageNumberText: previewPageNumber.text, previewPageNumberError: previewPageNumber.errorText,
            previewPdfLink: rotatedBox(pdfPageLinks.itemAt(0)),
            previewPdfBack: box(previewPdfBack), previewPdfForward: box(previewPdfForward),
            previewPassword: box(pdfPassword),
            previewPasswordPrompt: pdfPassword.visible ? pdfPassword.placeholderText : "",
            previewFind: box(previewFind), previewFindPrevious: box(findPrevious), previewFindOpen: previewDialog.findOpen,
            previewFindStatus: findStatus.text,
            previewFindQuery: findQuery.visible ? box(findQuery) : ({}),
            previewFrame: previewDialog.visible ? box(previewDialog.background) : ({}),
            previewTools: previewTools.visible ? box(previewTools) : ({}), previewToolsOpen: previewDialog.toolsOpen,
            previewToolsViewport: shortToolsScroll.visible ? box(shortToolsScroll) : ({}),
            previewOpenWith: previewDialog.visible ? box(previewOpenWith) : ({}),
            previewWrap: box(previewWrap), previewTextWrapped: previewWrap.checked,
            previewTextContentWidth: previewTextScroll.contentWidth,
            previewTextMatch: {start: previewText.selectionStart, end: previewText.selectionEnd,
                x: previewText.x + previewText.positionToRectangle(previewText.selectionStart).x,
                y: previewText.y + previewText.positionToRectangle(previewText.selectionStart).y,
                height: previewText.positionToRectangle(previewText.selectionStart).height,
                scrollX: previewTextScroll.contentItem.contentX,
                scrollY: previewTextScroll.contentItem.contentY}
        }
    }
    readonly property string positionLabel: visible ? filePreview.selectionPosition : ""
    padding: shortPanel ? 3 : width < 500 ? 6 : 12
    background: Rectangle {
        radius: previewDialog.shortPanel ? 8 : theme.tokens.radius.window
        color: theme.tokens.colors.window
        border.width: theme.highContrast ? 2 : 1
        border.color: theme.tokens.colors.border
        Rectangle {
            anchors.fill: parent
            anchors.margins: -3
            z: -1
            radius: parent.radius + 3
            color: "transparent"
            border.width: 3
            border.color: "#15000000"
            visible: !previewDialog.shortPanel && !theme.highContrast
        }
    }
    header: Item { implicitHeight: 0 }
    property real zoom: 1
    property int pdfRotation: 0
    property string pdfFitMode: "auto"
    readonly property real renderScale: browser.renderScale
    property bool findOpen: false
    property bool toolsOpen: false
    property bool outlineOpen: false
    property bool pdfPageTextOpen: false
    property var pageDestination: null
    readonly property bool showFind: findOpen && !toolsOpen && !outlineOpen
    readonly property bool showPdfPageText: pdfPageTextOpen && !toolsOpen && !outlineOpen
    // Use the heading's space for Find when the viewport can show only a few lines.
    readonly property bool findReplacesHeading: shortPanel && previewDialog.hostWindow.height < 130 && showFind
    readonly property bool textFind: filePreview.kind === "text"
    // Keep the labels for the displayed mode when the preview model is cleared.
    property bool textFindButtonLabel: false
    property bool textFindBarLabels: false
    readonly property bool paged: filePreview.kind === "pdf" || (filePreview.kind === "image" && filePreview.pages > 1)
    readonly property bool fitWidthRequested: pdfFitMode === "width" || (pdfFitMode === "auto" && shortPanel)
    readonly property bool fitPdfWidth: filePreview.kind === "pdf" && fitWidthRequested
    readonly property string pageFormat: filePreview.kind === "pdf" ? "PDF" : "TIFF"
    // Keep the toolbar footprint stable while the current page is rerendered.
    readonly property bool showZoomTools: (filePreview.kind === "image" || filePreview.kind === "pdf")
                                          && !filePreview.passwordRequired
    readonly property bool canFind: textFind ? filePreview.status === "ready"
        : filePreview.kind === "pdf" && filePreview.pages > 0 && !filePreview.passwordRequired
    readonly property var findView: filePreview.findView
    readonly property var outlineView: filePreview.outlineView
    readonly property var pdfPageTextView: filePreview.pdfPageTextView
    // Worker feedback has its own translation context. File contents, names,
    // page labels and bookmark titles are always displayed verbatim.
    function statusMessage(message) {
        return message ? qsTranslate("FilePreviewMessage", message) : ""
    }
    readonly property string previewMessage: statusMessage(filePreview.message)
    readonly property string pageTextMessage: statusMessage(pdfPageTextView?.message)
    readonly property int findScope: filePreview.findScope
    readonly property var match: findOpen && findView.match.page === filePreview.page ? findView.match : null
    onFindScopeChanged: {
        const hadPanelFocus = (findOpen && findBar.activeFocus) || pdfOutline.activeFocus
            || (pdfPageTextOpen && previewText.activeFocus)
        pdfRotation = 0
        pdfFitMode = "auto"
        outlineOpen = false
        pdfPageTextOpen = false
        previewImageScroll.clearPageHistory()
        findOpen = false
        findQuery.text = ""
        if (opened && hadPanelFocus)
            previewPane.forceActiveFocus()
    }
    onFindViewChanged: {
        if (textFind)
            Qt.callLater(previewTextScroll.revealMatch)
        else
            Qt.callLater(previewImageScroll.revealMatch)
    }
    onZoomChanged: if (visible) Qt.callLater(updatePreviewViewport)
    onPdfRotationChanged: if (visible) Qt.callLater(updatePreviewViewport)
    onFitWidthRequestedChanged: if (visible) Qt.callLater(updatePreviewViewport)
    onRenderScaleChanged: if (visible) Qt.callLater(updatePreviewViewport)
    shortPanelLimit: previewDialog.hostWindow.width < 400 ? 300 : 240
    shortHeading: (positionLabel ? positionLabel + "   " : "") + (filePreview.name || title)
    showShortHeading: !findReplacesHeading
    regularWidth: Math.max(0, Math.min(840, previewDialog.hostWindow.contentItem.width - 24))
    regularHeight: Math.max(0, Math.min(640, previewDialog.hostWindow.contentItem.height - 24))
    onShortPanelChanged: {
        if (!shortPanel && toolsOpen)
            setTools(false)
        if (visible)
            Qt.callLater(updatePreviewViewport)
    }
    modal: false
    focus: true
    title: qsTr("Quick Preview")
    closePolicy: Popup.CloseOnPressOutside
    standardButtons: Dialog.Close
    onAboutToShow: {
        const button = standardButton(Dialog.Close)
        if (button) button.text = qsTr("Close")
    }
    footer: DialogButtonBox {
        background: Item {}
        delegate: PreviewButton {}
        padding: previewDialog.shortPanel ? 2 : 10
        PreviewButton {
            id: previewTools
            visible: previewDialog.shortPanel
            text: previewDialog.outlineOpen ? qsTranslate("Files", "Back") : previewDialog.toolsOpen ? qsTr("Hide tools") : qsTr("Tools")
            Accessible.name: previewDialog.outlineOpen ? qsTr("Back to PDF preview") : text
            DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
            onClicked: {
                if (previewDialog.outlineOpen) previewDialog.closeOutline()
                else previewDialog.setTools(!previewDialog.toolsOpen)
            }
        }
        PreviewButton {
            id: previewOpenWith
            text: qsTranslate("Files", "Open With…")
            enabled: !browser.busy && filePreview.canOpenWith
            DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
            onClicked: filePreview.openWith()
        }
    }
    onRejected: filePreview.close()
    onClosed: {
        toolsOpen = false
        outlineOpen = false
        pdfPageTextOpen = false
        previewImageScroll.clearPageHistory()
        if (filePreview.opened) filePreview.close()
        Qt.callLater(previewDialog.hostWindow.focusFiles)
    }
    // Resolve Escape before Qt's asynchronous accessibility key delivery can
    // move it past a pointer press that changes the file and clears Find.
    Shortcut {
        sequence: "Escape"
        enabled: previewDialog.opened && previewDialog.activeFocus
        autoRepeat: false
        onActivated: {
            if (previewDialog.toolsOpen) previewDialog.setTools(false)
            else if (previewDialog.outlineOpen) previewDialog.closeOutline()
            else if (previewDialog.findOpen) previewDialog.closeFind()
            else if (previewDialog.pdfPageTextOpen) previewDialog.closePdfPageText()
            else filePreview.close()
        }
    }
    onOpened: {
        zoom = 1
        pdfRotation = 0
        pdfFitMode = "auto"
        previewPane.forceActiveFocus()
        Qt.callLater(updatePreviewViewport)
        focusContent()
    }
    function setTools(open) {
        toolsOpen = open
        if (open) {
            shortToolsScroll.contentY = shortToolsScroll.originY
            shortToolsScroll.forceActiveFocus()
        } else if (findOpen) {
            findQuery.forceActiveFocus()
        } else {
            previewPane.forceActiveFocus()
            focusContent()
        }
    }
    function navigateFile(event) {
        if (!opened || toolsOpen || outlineOpen || findOpen || pdfPageTextOpen
                || (event.modifiers & ~Qt.KeypadModifier) !== Qt.NoModifier
                || (event.key !== Qt.Key_Left && event.key !== Qt.Key_Right))
            return false
        if (!event.isAutoRepeat)
            filePreview.stepFile(event.key === Qt.Key_Right ? 1 : -1)
        event.accepted = true
        return true
    }
    function focusContent() {
        const focused = previewDialog.hostWindow.activeFocusItem
        // A disabled navigation button can leave focus on the popup itself.
        if (!opened || !previewDialog.hostWindow.active || toolsOpen || outlineOpen || filePreview.busy
                || (focused !== previewPane && focused !== previewPane.parent))
            return
        if (filePreview.passwordRequired) {
            pdfPassword.forceActiveFocus()
            return
        }
        if (filePreview.status !== "ready") return
        if (previewText.visible)
            previewText.forceActiveFocus()
        else if (previewImage.visible)
            previewImage.forceActiveFocus()
    }
    function openFind() {
        if (!canFind) return
        if (outlineOpen) closeOutline()
        if (pdfPageTextOpen) closePdfPageText()
        toolsOpen = false
        textFindBarLabels = textFind
        findOpen = true
        Qt.callLater(() => {
            if (findOpen) {
                findQuery.forceActiveFocus(Qt.ShortcutFocusReason)
                findQuery.selectAll()
            }
        })
    }
    function closeFind() {
        findOpen = false
        findQuery.text = ""
        filePreview.clearFind()
        if (textFind)
            previewText.forceActiveFocus(Qt.OtherFocusReason)
        else
            previewImage.forceActiveFocus(Qt.OtherFocusReason)
    }
    function submitFind() {
        if (textFind)
            filePreview.findPlainText(findQuery.text, previewText.getText(0, previewText.length))
        else
            filePreview.findText(findQuery.text)
    }
    function toggleOutline() {
        if (outlineOpen) {
            closeOutline()
            return
        }
        if (pdfPageTextOpen) closePdfPageText()
        outlineOpen = true
        toolsOpen = false
        pdfOutline.focusCurrentPage()
        pdfOutline.forceActiveFocus(Qt.OtherFocusReason)
        filePreview.loadOutline()
    }
    function closeOutline() {
        outlineOpen = false
        filePreview.cancelOutline()
        if (findOpen)
            findQuery.forceActiveFocus(Qt.OtherFocusReason)
        else {
            previewPane.forceActiveFocus(Qt.OtherFocusReason)
            focusContent()
        }
    }
    function togglePdfPageText() {
        if (pdfPageTextOpen) {
            closePdfPageText()
            return
        }
        if (outlineOpen) closeOutline()
        if (findOpen) closeFind()
        pdfPageTextOpen = true
        toolsOpen = false
        filePreview.loadPdfPageText()
        Qt.callLater(() => {
            if (showPdfPageText) previewText.forceActiveFocus(Qt.OtherFocusReason)
        })
    }
    function closePdfPageText() {
        pdfPageTextOpen = false
        filePreview.clearPdfPageText()
        previewPane.forceActiveFocus(Qt.OtherFocusReason)
        focusContent()
    }
    function changeZoom(value, anchor) {
        const limited = Math.max(0.5, Math.min(8, value))
        if (zoom === limited) return
        zoom = limited
        if (anchor) previewImageScroll.reframe(anchor)
    }
    function fit(mode) {
        pdfFitMode = mode
        changeZoom(1)
    }
    function updatePreviewViewport() {
        previewImageScroll.reframe()
        filePreview.viewport(Math.round(previewViewport.width * renderScale * zoom),
                             Math.round(previewViewport.height * renderScale * zoom),
                             fitWidthRequested, pdfRotation % 2 === 1)
    }
    contentItem: GridLayout {
        id: previewPane
        focus: true
        columns: 1
        rowSpacing: previewDialog.findReplacesHeading ? 0 : previewDialog.shortPanel ? 2 : 6
        Keys.onSpacePressed: filePreview.close()
        Keys.onPressed: event => {
            const modifiers = event.modifiers & ~Qt.KeypadModifier
            if (previewDialog.canFind && (modifiers === Qt.ControlModifier || modifiers === Qt.MetaModifier)
                    && event.key === Qt.Key_F) {
                if (!event.isAutoRepeat)
                    previewDialog.openFind()
                event.accepted = true
            } else if (!previewDialog.outlineOpen && previewDialog.findOpen
                    && ((event.key === Qt.Key_F3 && (modifiers === Qt.NoModifier || modifiers === Qt.ShiftModifier))
                        || (event.key === Qt.Key_G && (modifiers & ~Qt.ShiftModifier) === Qt.MetaModifier))) {
                if (!event.isAutoRepeat)
                    filePreview.stepMatch((modifiers & Qt.ShiftModifier) ? -1 : 1)
                event.accepted = true
            } else if (previewDialog.paged && modifiers === Qt.NoModifier
                    && (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown)) {
                if (!event.isAutoRepeat)
                    filePreview.stepPage(event.key === Qt.Key_PageDown ? 1 : -1)
                event.accepted = true
            } else if (filePreview.kind === "image" && event.matches(StandardKey.Copy)) {
                if (!event.isAutoRepeat) filePreview.copyImage()
                event.accepted = true
            } else if (previewDialog.showZoomTools && previewZoomOut.enabled) {
                const control = modifiers === Qt.ControlModifier
                let targetZoom
                if (event.matches(StandardKey.ZoomIn) || (control && event.key === Qt.Key_Equal))
                    targetZoom = previewDialog.zoom * 1.5
                else if (event.matches(StandardKey.ZoomOut) || (control && event.key === Qt.Key_Minus))
                    targetZoom = previewDialog.zoom / 1.5
                else if (control && event.key === Qt.Key_0) {
                    if (!event.isAutoRepeat) previewDialog.fit("auto")
                    event.accepted = true
                    return
                }
                else
                    return
                if (!event.isAutoRepeat)
                    previewDialog.changeZoom(targetZoom)
                event.accepted = true
            }
        }
        RowLayout {
            visible: !previewDialog.shortPanel
            Layout.row: 0
            Layout.fillWidth: true
            Layout.preferredHeight: 32
            Layout.minimumHeight: 32
            Layout.maximumHeight: 32
            spacing: 8
            ToolbarGlyph {
                symbol: "visible"
                ink: theme.tokens.colors.muted
                cutout: theme.tokens.colors.window
            }
            Label {
                Layout.fillWidth: true
                text: filePreview.name
                textFormat: Text.PlainText
                font.pixelSize: theme.tokens.font.body + 2
                font.weight: Font.DemiBold
                elide: Text.ElideMiddle
                color: theme.tokens.colors.text
                Accessible.name: previewDialog.title + " — " + text
            }
            Label {
                id: previewPosition
                Layout.preferredHeight: 24
                visible: !!text
                text: previewDialog.positionLabel
                leftPadding: 10
                rightPadding: 10
                verticalAlignment: Text.AlignVCenter
                color: theme.tokens.colors.muted
                background: Rectangle {
                    implicitHeight: 24
                    radius: height / 2
                    color: theme.tokens.colors.sidebar
                }
            }
        }
        GridLayout {
            id: previewToolbar
            parent: previewDialog.shortPanel ? shortToolsBody : previewPane
            readonly property bool stacked: previewDialog.availableWidth < fileNavigation.implicitWidth
                                              + documentTools.implicitWidth + previewRetry.implicitWidth + 2 * columnSpacing
            readonly property bool pdfActionsOnFirstRow: previewDialog.availableWidth >= fileNavigation.implicitWidth
                + documentTools.implicitWidth + previewRetry.implicitWidth + pdfActions.implicitWidth + 3 * columnSpacing
            Layout.fillWidth: true
            Layout.row: 1
            Layout.fillHeight: false
            columnSpacing: 6
            rowSpacing: 4
            RowLayout {
                id: fileNavigation
                Layout.row: 0
                Layout.column: 0
                Layout.minimumHeight: 28
                Layout.preferredHeight: 28
                Layout.maximumHeight: 28
                PreviewButton {
                    id: previewPrevious
                    text: qsTr("Previous file")
                    implicitWidth: 34
                    Accessible.name: text
                    ToolTip.text: text
                    ToolTip.delay: 500
                    ToolTip.visible: hovered
                    enabled: previewDialog.opened && filePreview.canPreviewPrevious
                    contentItem: PreviewArrow { symbol: "back" }
                    onClicked: filePreview.stepFile(-1)
                }
                PreviewButton {
                    id: previewNext
                    text: qsTr("Next file")
                    implicitWidth: 34
                    Accessible.name: text
                    ToolTip.text: text
                    ToolTip.delay: 500
                    ToolTip.visible: hovered
                    enabled: previewDialog.opened && filePreview.canPreviewNext
                    contentItem: PreviewArrow { symbol: "forward" }
                    onClicked: filePreview.stepFile(1)
                }
            }
            RowLayout {
                id: documentTools
                Layout.row: previewToolbar.stacked ? 1 : 0
                Layout.column: previewToolbar.stacked ? 0 : 1
                Layout.columnSpan: previewToolbar.stacked ? 2 : 1
                Layout.fillWidth: true
                Layout.minimumHeight: 28
                Layout.preferredHeight: 28
                Layout.maximumHeight: 28
                PreviewButton {
                    id: previewPagePrevious
                    implicitWidth: 28
                    visible: previewDialog.paged && !filePreview.passwordRequired
                    text: "‹"
                    Accessible.name: qsTr("Previous %1 page").arg(previewDialog.pageFormat)
                    enabled: filePreview.canTurnPage && !browser.busy && filePreview.page > 1
                    onClicked: filePreview.stepPage(-1)
                }
                Label {
                    visible: !previewDialog.paged
                    Layout.fillWidth: true
                    Layout.preferredWidth: 96
                    Layout.minimumWidth: 0
                    text: (filePreview.details || "").replace(/ · Limited preview$/, qsTr(" · Limited preview"))
                    elide: Text.ElideRight
                    color: theme.tokens.colors.muted
                }
                TextField {
                    id: previewPageNumber
                    objectName: "previewPageNumber"
                    visible: previewDialog.paged && filePreview.pages > 0
                    readOnly: filePreview.busy || browser.busy || filePreview.pageLabelLookupBusy
                    property int viewRevision: filePreview.viewRevision
                    readonly property bool labelMode: filePreview.hasPageLabels
                    readonly property string pageLabel: filePreview.pageLabel
                    readonly property string labelHelp: qsTr("Enter a page label, or # followed by the page number.")
                    property string errorText: ""
                    Layout.preferredWidth: 58
                    Layout.minimumWidth: 44
                    Layout.fillHeight: true
                    horizontalAlignment: TextInput.AlignHCenter
                    selectByMouse: true
                    inputMethodHints: labelMode ? Qt.ImhNoPredictiveText : Qt.ImhDigitsOnly
                    Accessible.name: qsTr("%1 page number").arg(previewDialog.pageFormat)
                    Accessible.description: errorText || qsTr("Page %1 of %2. ").arg(filePreview.page).arg(filePreview.pages)
                        + (labelMode ? (pageLabel ? qsTr("Page label %1. ").arg(pageLabel) : "") + labelHelp
                                     : qsTr("Press Enter to go to a page."))
                    ToolTip.visible: labelMode && hovered
                    ToolTip.text: labelHelp
                    function resetPage() {
                        if (labelMode && pageLabel)
                            text = pageLabel.startsWith("#") ? "#" + pageLabel : pageLabel
                        else
                            text = (labelMode ? "#" : "") + filePreview.page
                        errorText = ""
                    }
                    function finishPageJump() {
                        resetPage()
                        if (previewDialog.toolsOpen)
                            previewDialog.setTools(false)
                        if (previewDialog.showPdfPageText)
                            previewText.forceActiveFocus(Qt.OtherFocusReason)
                        else
                            previewImage.forceActiveFocus(Qt.OtherFocusReason)
                    }
                    function showPageError(message) {
                        errorText = message
                        Accessible.announce(message, Accessible.Polite)
                    }
                    Component.onCompleted: resetPage()
                    onViewRevisionChanged: resetPage()
                    onLabelModeChanged: if (!activeFocus) resetPage()
                    onPageLabelChanged: if (!activeFocus) resetPage()
                    onActiveFocusChanged: if (!activeFocus && !filePreview.pageLabelLookupBusy) resetPage()
                    onTextEdited: errorText = ""
                    onAccepted: {
                        if (readOnly)
                            return
                        const value = text.trim()
                        if (labelMode && (!value.startsWith("#") || value.startsWith("##"))) {
                            if (!filePreview.lookupPageLabel(value.startsWith("##") ? value.slice(1) : value))
                                showPageError(labelHelp)
                            return
                        }
                        const number = labelMode ? value.slice(1) : value
                        const page = Number(number)
                        if (!/^[0-9]+$/.test(number) || page < 1 || page > filePreview.pages) {
                            showPageError(labelMode ? qsTr("Enter a page number from #1 to #%1.").arg(filePreview.pages)
                                                    : qsTr("Enter a page from 1 to %1.").arg(filePreview.pages))
                            return
                        }
                        if (filePreview.goToPage(page))
                            finishPageJump()
                    }
                    Connections {
                        target: filePreview
                        function onPageLabelLookupFinished(success, message) {
                            if (!success)
                                previewPageNumber.showPageError(previewDialog.statusMessage(message))
                            else if (previewDialog.hostWindow.active && previewDialog.activeFocus)
                                previewPageNumber.finishPageJump()
                            else
                                previewPageNumber.resetPage()
                        }
                    }
                }
                Label {
                    visible: previewPageNumber.visible
                    text: previewPageNumber.labelMode ? "(" + filePreview.page + "/" + filePreview.pages + ")" : qsTr("of %1").arg(filePreview.pages)
                    color: theme.tokens.colors.muted
                }
                PreviewButton {
                    id: previewPageNext
                    implicitWidth: 28
                    visible: previewPagePrevious.visible
                    text: "›"
                    Accessible.name: qsTr("Next %1 page").arg(previewDialog.pageFormat)
                    enabled: filePreview.canTurnPage && !browser.busy && filePreview.page < filePreview.pages
                    onClicked: filePreview.stepPage(1)
                }
                PreviewButton { id: previewZoomOut; visible: previewDialog.showZoomTools; enabled: filePreview.canZoom; text: "−"; Accessible.name: qsTr("Zoom out"); implicitWidth: 28; onClicked: previewDialog.changeZoom(previewDialog.zoom / 1.5) }
                PreviewButton { id: previewZoomIn; visible: previewZoomOut.visible; enabled: previewZoomOut.enabled; text: "+"; Accessible.name: qsTr("Zoom in"); implicitWidth: 28; onClicked: previewDialog.changeZoom(previewDialog.zoom * 1.5) }
                PreviewButton {
                    id: previewFit
                    visible: previewZoomOut.visible
                    enabled: previewZoomOut.enabled
                    text: qsTr("Fit")
                    Accessible.name: previewDialog.shortPanel && filePreview.kind === "pdf" ? qsTr("Fit PDF width") : text
                    ToolTip.visible: hovered && filePreview.kind === "pdf"
                    ToolTip.text: qsTr("Automatic fit")
                    implicitWidth: 36
                    onClicked: previewDialog.fit("auto")
                }
                PreviewButton {
                    id: previewRotate
                    visible: filePreview.kind === "pdf" && previewDialog.showZoomTools
                    enabled: filePreview.canZoom
                    implicitWidth: 30
                    text: "↻"
                    Accessible.name: qsTr("Rotate PDF clockwise")
                    ToolTip.visible: hovered
                    ToolTip.text: Accessible.name
                    onClicked: previewDialog.pdfRotation = (previewDialog.pdfRotation + 1) % 4
                }
                Item { Layout.fillWidth: true; visible: previewDialog.paged }
            }
            RowLayout {
                id: pdfActions
                Layout.row: previewToolbar.pdfActionsOnFirstRow ? 0 : (previewToolbar.stacked ? 2 : 1)
                Layout.column: previewToolbar.pdfActionsOnFirstRow ? 2 : 0
                Layout.columnSpan: previewToolbar.pdfActionsOnFirstRow ? 1 : (previewToolbar.stacked ? 2 : 3)
                Layout.alignment: Qt.AlignLeft | Qt.AlignVCenter
                visible: filePreview.kind === "pdf" && previewDialog.showZoomTools
                PreviewButton {
                    id: previewPdfFit
                    enabled: filePreview.canZoom
                    implicitWidth: 84
                    text: previewDialog.fitPdfWidth ? qsTr("Fit Page") : qsTr("Fit Width")
                    onClicked: previewDialog.fit(previewDialog.fitPdfWidth ? "page" : "width")
                }
                PreviewButton {
                    id: previewContents
                    enabled: previewDialog.outlineOpen || (filePreview.pages > 0 && filePreview.status === "ready")
                    text: qsTr("Contents")
                    checkable: true
                    checked: previewDialog.outlineOpen
                    onClicked: previewDialog.toggleOutline()
                }
                PreviewButton {
                    id: previewPdfBack
                    implicitWidth: 28
                    text: "←"
                    Accessible.name: qsTr("Previous PDF reading position")
                    ToolTip.visible: hovered
                    ToolTip.text: Accessible.name
                    enabled: previewImageScroll.historyReady && previewImageScroll.pageBack.length > 0
                    onClicked: previewImageScroll.moveHistory(true)
                }
                PreviewButton {
                    id: previewPdfForward
                    implicitWidth: 28
                    text: "→"
                    Accessible.name: qsTr("Next PDF reading position")
                    ToolTip.visible: hovered
                    ToolTip.text: Accessible.name
                    enabled: previewImageScroll.historyReady && previewImageScroll.pageForward.length > 0
                    onClicked: previewImageScroll.moveHistory(false)
                }
            }
            PreviewButton {
                id: previewRetry
                Layout.row: 0
                Layout.column: previewToolbar.stacked ? 1 : (pdfActions.visible && previewToolbar.pdfActionsOnFirstRow ? 3 : 2)
                Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
                text: qsTr("Retry")
                enabled: !filePreview.busy
                onClicked: filePreview.retry()
            }
        }
        StackLayout {
            parent: previewDialog.shortPanel && !previewDialog.showFind ? shortToolsBody : previewPane
            Layout.row: 2
            Layout.fillWidth: true
            Layout.preferredHeight: previewDialog.findReplacesHeading ? 24 : 32
            Layout.minimumHeight: Layout.preferredHeight
            Layout.maximumHeight: Layout.preferredHeight
            currentIndex: previewDialog.showFind ? 1 : 0
            RowLayout {
                Layout.fillWidth: true
                Label {
                    id: previewStatus
                    readonly property bool hasCopyResult: visible && text.length > 0 && text === copyNotice.result
                    Layout.fillWidth: true
                    Layout.preferredHeight: 32
                    Layout.minimumHeight: 32
                    Layout.maximumHeight: 32
                    leftPadding: 4
                    rightPadding: 4
                    maximumLineCount: 2
                    elide: Text.ElideRight
                    text: previewPageNumber.errorText || (previewDialog.pdfPageTextOpen && previewDialog.pdfPageTextView.limited
                        ? previewDialog.pageTextMessage : "") || (previewDialog.pdfPageTextOpen && previewDialog.pdfPageTextView.recognized
                        ? qsTr("Recognized text") : "") || (filePreview.pageLabelLookupBusy ? qsTr("Looking up page label…")
                        : filePreview.busy ? qsTr("Loading preview…") : previewDialog.previewMessage)
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    color: previewPageNumber.errorText ? theme.tokens.colors.errorStrong : theme.tokens.colors.muted
                    Accessible.name: text
                    Accessible.focusable: hasCopyResult
                    onHasCopyResultChanged: {
                        // Qt only removes a tab stop after it has lost focus.
                        if (!hasCopyResult && activeFocus) {
                            previewPane.forceActiveFocus(Qt.OtherFocusReason)
                            previewDialog.focusContent()
                        }
                        activeFocusOnTab = hasCopyResult
                    }
                    background: Rectangle {
                        visible: previewStatus.activeFocus && previewStatus.hasCopyResult && previewDialog.hostWindow.active
                        color: "transparent"
                        border.width: 2
                        border.color: theme.tokens.colors.focus
                    }
                }
                PreviewButton {
                    id: previewAnimation
                    visible: filePreview.canPlayAnimation
                    enabled: !browser.busy
                    text: filePreview.animationLoading ? qsTranslate("Files", "Cancel") : filePreview.animationPlaying ? qsTr("Pause") : qsTr("Play")
                    Accessible.name: qsTr("%1 animation").arg(text)
                    onClicked: filePreview.toggleAnimation()
                }
                PreviewButton { id: previewCopyImage; text: qsTr("Copy Image"); visible: filePreview.kind === "image"; enabled: filePreview.canCopyImage && !browser.busy; onClicked: filePreview.copyImage() }
                CheckBox {
                    id: previewWrap
                    text: qsTr("Wrap text")
                    checked: true
                    visible: previewDialog.textFind
                    onToggled: if (checked)
                        previewTextScroll.contentItem.contentX = previewTextScroll.contentItem.originX
                }
                PreviewButton {
                    id: previewPdfPageText
                    text: qsTr("Page Text")
                    visible: filePreview.kind === "pdf" && !filePreview.passwordRequired
                    enabled: previewDialog.pdfPageTextOpen || filePreview.status === "ready"
                    checkable: true
                    checked: previewDialog.pdfPageTextOpen
                    onClicked: previewDialog.togglePdfPageText()
                }
                PreviewButton {
                    id: previewPdfCopyText
                    text: qsTr("Copy Text")
                    visible: previewDialog.pdfPageTextOpen && !previewDialog.pdfPageTextView.canRecognize
                    enabled: previewText.length > 0
                    focusPolicy: Qt.TabFocus
                    onClicked: {
                        const fullPage = !previewText.selectedText.length
                        if (fullPage) previewText.selectAll()
                        previewText.copy()
                        if (fullPage) previewText.deselect()
                    }
                }
                PreviewButton {
                    id: previewPdfRecognize
                    text: previewDialog.pdfPageTextView.recognizing ? qsTr("Recognizing…") : qsTr("Recognize Text")
                    visible: previewDialog.pdfPageTextOpen && previewDialog.pdfPageTextView.canRecognize
                    enabled: !previewDialog.pdfPageTextView.busy && filePreview.status === "ready"
                    onClicked: {
                        filePreview.recognizePdfPageText(previewDialog.pdfRotation * 90)
                        if (previewDialog.toolsOpen)
                            previewDialog.setTools(false)
                        previewText.forceActiveFocus(Qt.OtherFocusReason)
                    }
                }
                PreviewButton {
                    id: previewFind
                    text: qsTr("Find")
                    Accessible.name: previewDialog.textFindButtonLabel ? qsTr("Find in text") : qsTr("Find in PDF")
                    visible: previewDialog.canFind && !previewDialog.findOpen
                    onClicked: previewDialog.openFind()
                }
            }
            FocusScope {
                id: findBar
                implicitHeight: findControls.implicitHeight
                RowLayout {
                    id: findControls
                    width: parent.width
                    anchors.verticalCenter: parent.verticalCenter
                    TextField {
                        id: findQuery
                        Layout.fillWidth: true
                        placeholderText: previewDialog.textFindBarLabels ? qsTr("Find in text") : qsTr("Find in PDF")
                        Accessible.name: previewDialog.textFindBarLabels ? qsTr("Text search") : qsTr("PDF search text")
                        Accessible.description: qsTr("Press Enter to search or go to the next match.")
                        maximumLength: 256
                        selectByMouse: true
                        Keys.priority: Keys.BeforeItem
                        Keys.onPressed: event => {
                            if (!inputMethodComposing && !event.isAutoRepeat && event.key === Qt.Key_G
                                    && (event.modifiers & ~Qt.ShiftModifier) === Qt.MetaModifier) {
                                filePreview.stepMatch((event.modifiers & Qt.ShiftModifier) ? -1 : 1)
                                event.accepted = true
                            } else if (!inputMethodComposing && !event.isAutoRepeat && event.key === Qt.Key_F
                                       && event.modifiers === Qt.MetaModifier) {
                                selectAll()
                                event.accepted = true
                            } else {
                                Luma.TextCommands.handle(findQuery, event)
                            }
                        }
                        onTextChanged: if (previewDialog.findOpen) filePreview.clearFind()
                        onAccepted: previewDialog.submitFind()
                    }
                    Label {
                        id: findStatus
                        Layout.maximumWidth: findBar.width * 0.34
                        elide: Text.ElideRight
                        visible: previewDialog.findOpen && text !== ""
                        color: theme.tokens.colors.muted
                        text: {
                            const view = previewDialog.findView
                            if (view.busy) return qsTr("Searching PDF…")
                            if (view.error) return previewDialog.statusMessage(view.error)
                            if (!view.searched) return ""
                            if (!view.count) return view.limited ? qsTr("No matches within the search limit.") : qsTr("No matches.")
                            return (view.limited ? qsTr("%1 of %2 matches found within the search limit")
                                                 : qsTr("%1 of %2 matches")).arg(view.index).arg(view.count)
                        }
                        onTextChanged: findNotice.replaceResult()
                    }
                    PreviewButton {
                        id: findPrevious
                        text: "‹"
                        Accessible.name: previewDialog.textFindBarLabels ? qsTr("Previous text match") : qsTr("Previous PDF match")
                        implicitWidth: 28
                        enabled: previewDialog.findView.count > 0 && !browser.busy
                        onClicked: filePreview.stepMatch(-1)
                    }
                    PreviewButton {
                        id: findNext
                        text: "›"
                        Accessible.name: previewDialog.textFindBarLabels ? qsTr("Next text match") : qsTr("Next PDF match")
                        implicitWidth: 28
                        enabled: findQuery.text.trim() !== "" && !previewDialog.findView.busy
                            && !browser.busy
                        onClicked: previewDialog.submitFind()
                    }
                    PreviewButton {
                        text: "×"
                        Accessible.name: previewDialog.textFindBarLabels ? qsTr("Close text search") : qsTr("Close PDF search")
                        implicitWidth: 28
                        onClicked: previewDialog.closeFind()
                    }
                }
                Item {
                    id: findNotice
                    anchors.fill: parent
                    readonly property bool canAnnounce: previewDialog.hostWindow.active && previewDialog.opened && previewDialog.findOpen
                    property string legacyText: ""
                    visible: canAnnounce && legacyText.length > 0
                    Accessible.role: Accessible.Notification
                    Accessible.name: legacyText
                    Accessible.focusable: false

                    function clear() {
                        findAnnouncement.stop()
                        legacyText = ""
                    }
                    function replaceResult() {
                        clear()
                        if (!canAnnounce || !findStatus.text || previewDialog.findView.busy)
                            return
                        // Let legacy readers finish echoing the query before showing a notification.
                        findAnnouncement.interval = browser.has_announcement_listener() ? 350 : 1200
                        findAnnouncement.start()
                    }
                    onCanAnnounceChanged: if (!canAnnounce) clear()

                    Timer {
                        id: findAnnouncement
                        onTriggered: {
                            if (!findNotice.canAnnounce || !findStatus.text || previewDialog.findView.busy)
                                return
                            if (browser.has_announcement_listener())
                                findStatus.Accessible.announce(findStatus.text, Accessible.Polite)
                            else
                                findNotice.legacyText = findStatus.text
                        }
                    }
                }
            }
        }
        Item {
            id: previewViewport
            Layout.row: 3
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 0
            clip: true
            onWidthChanged: if (previewDialog.visible) Qt.callLater(previewDialog.updatePreviewViewport)
            onHeightChanged: if (previewDialog.visible) Qt.callLater(previewDialog.updatePreviewViewport)
            Item {
                id: copyNotice
                anchors.fill: parent
                readonly property bool canAnnounce: previewDialog.hostWindow.active && previewDialog.opened
                readonly property string result: previewDialog.statusMessage(filePreview.copyNotice)
                property string legacyText: ""
                property int addressEdits: 0
                property bool waitingForInput: false
                visible: canAnnounce && legacyText.length > 0
                Accessible.role: Accessible.Notification
                Accessible.name: legacyText
                Accessible.focusable: false

                function clear() {
                    copyAnnouncement.stop()
                    waitingForInput = false
                    legacyText = ""
                }
                function publish() {
                    if (!canAnnounce || !result.length)
                        return
                    if (browser.has_announcement_listener())
                        previewStatus.Accessible.announce(result, Accessible.Polite)
                    else if (addressEdits >= 24 && copyAddressQuiet.running)
                        waitingForInput = true
                    else
                        legacyText = result
                }
                onCanAnnounceChanged: if (!canAnnounce) clear()
                onResultChanged: {
                    clear()
                    if (canAnnounce && result.length > 0) {
                        copyAnnouncement.interval = browser.has_announcement_listener() ? 350 : 1200
                        copyAnnouncement.start()
                    }
                }
                Timer {
                    id: copyAnnouncement
                    onTriggered: copyNotice.publish()
                }
                Connections {
                    target: address
                    function onTextEdited() {
                        copyNotice.addressEdits += 1
                        copyAddressQuiet.restart()
                    }
                }
                Timer {
                    id: copyAddressQuiet
                    // A burst of address edits can leave key echo queued in legacy readers.
                    interval: 6000
                    onTriggered: {
                        copyNotice.addressEdits = 0
                        if (copyNotice.waitingForInput) {
                            copyNotice.waitingForInput = false
                            copyNotice.publish()
                        }
                    }
                }
            }
            RowLayout {
                id: passwordPrompt
                anchors.centerIn: parent
                width: Math.max(0, Math.min(parent.width - 16, 360))
                visible: filePreview.passwordRequired
                onVisibleChanged: if (visible) Qt.callLater(() => {
                    if (visible && previewDialog.opened && !previewDialog.toolsOpen && !filePreview.busy)
                        pdfPassword.forceActiveFocus()
                })
                enabled: !previewDialog.toolsOpen && !previewDialog.outlineOpen
                function submit() {
                    if (filePreview.busy || !pdfPassword.length) return
                    const accepted = filePreview.unlockPdf(pdfPassword.text)
                    pdfPassword.clear()
                    if (accepted) previewPane.forceActiveFocus()
                }
                Item {
                    Layout.fillWidth: true
                    implicitHeight: pdfPassword.implicitHeight
                    implicitWidth: pdfPassword.implicitWidth
                    TextField {
                        id: pdfPassword
                        anchors.fill: parent
                        placeholderText: previewDialog.shortPanel && previewDialog.previewMessage ? previewDialog.previewMessage : qsTr("PDF password")
                        // Qt text events can carry the raw edit. Expose only the sibling's mask to AT-SPI.
                        Accessible.ignored: true
                        Accessible.role: Accessible.Pane
                        echoMode: TextInput.Password
                        passwordMaskDelay: 0
                        inputMethodHints: Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText
                        maximumLength: 256
                        readOnly: filePreview.busy || browser.busy
                        onVisibleChanged: if (!visible) clear()
                        onAccepted: passwordPrompt.submit()
                    }
                    Item {
                        anchors.fill: parent
                        readonly property string text: "•".repeat(pdfPassword.length)
                        Accessible.role: Accessible.EditableText
                        Accessible.name: qsTr("PDF password")
                        Accessible.labelledBy: previewStatus
                        Accessible.description: previewDialog.previewMessage ? qsTr("PDF password. %1").arg(previewDialog.previewMessage) : ""
                        Accessible.passwordEdit: true
                        Accessible.focused: pdfPassword.activeFocus
                        Accessible.onPressAction: pdfPassword.forceActiveFocus()
                        onActiveFocusChanged: if (activeFocus) pdfPassword.forceActiveFocus()
                    }
                }
                PreviewButton {
                    text: qsTr("Unlock")
                    enabled: !pdfPassword.readOnly && pdfPassword.length > 0
                    onClicked: passwordPrompt.submit()
                }
            }
            Flickable {
                id: previewImageScroll
                property var viewMetrics: null
                property int revealedMatch: -1
                property var pageBack: []
                property var pageForward: []
                readonly property bool historyReady: previewDialog.opened && filePreview.kind === "pdf"
                    && filePreview.status === "ready" && previewImage.status === Image.Ready && !browser.busy
                    && !previewDialog.pageDestination && previewImage.paintedWidth > 0 && previewImage.paintedHeight > 0
                    && viewMetrics !== null && viewMetrics.revision === filePreview.viewRevision
                readonly property bool pointerPannable: enabled && visible && previewDialog.hostWindow.active && previewDialog.opened
                    && filePreview.status === "ready" && previewImage.status === Image.Ready
                    && viewMetrics !== null && viewMetrics.revision === filePreview.viewRevision
                    && (contentWidth > width || contentHeight > height)
                width: viewMetrics ? viewMetrics.width : 0
                height: viewMetrics ? viewMetrics.height : 0
                visible: !previewDialog.showPdfPageText && !filePreview.passwordRequired
                    && (filePreview.kind === "image" || filePreview.kind === "pdf")
                enabled: !previewDialog.toolsOpen && !previewDialog.outlineOpen
                onVisibleChanged: if (visible) {
                    Qt.callLater(reframe)
                    Qt.callLater(revealPageDestination)
                }
                clip: true
                acceptedButtons: Qt.NoButton
                contentWidth: viewMetrics ? viewMetrics.contentWidth : 0
                contentHeight: viewMetrics ? viewMetrics.contentHeight : 0
                function positionWithinBounds(x, y) {
                    contentX = originX + Math.max(0, Math.min(contentWidth - width, x))
                    contentY = originY + Math.max(0, Math.min(contentHeight - height, y))
                }
                function pan(dx, dy) {
                    cancelFlick()
                    positionWithinBounds(contentX - originX + dx, contentY - originY + dy)
                }
                function pagePoint(x, y) {
                    return previewImage.mapToItem(contentItem,
                        (previewImage.width - previewImage.paintedWidth) / 2 + x * previewImage.paintedWidth,
                        (previewImage.height - previewImage.paintedHeight) / 2 + y * previewImage.paintedHeight)
                }
                function clearPageHistory() {
                    pageBack = []
                    pageForward = []
                    previewDialog.pageDestination = null
                }
                function currentReadingPosition() {
                    const center = previewImage.mapFromItem(contentItem,
                        contentX - originX + width / 2, contentY - originY + height / 2)
                    const left = (previewImage.width - previewImage.paintedWidth) / 2
                    const top = (previewImage.height - previewImage.paintedHeight) / 2
                    return {page: filePreview.page, center: {
                        x: Math.max(0, Math.min(1, (center.x - left) / previewImage.paintedWidth)),
                        y: Math.max(0, Math.min(1, (center.y - top) / previewImage.paintedHeight))
                    }}
                }
                function remember(history, location) {
                    // Keep at most 64 positions in either direction.
                    return history.slice(-63).concat([location])
                }
                function followDestination(entry) {
                    const position = entry.position
                    const positioned = position && Object.keys(position).length > 0
                    const source = historyReady && (positioned || entry.page !== filePreview.page)
                        ? currentReadingPosition() : null
                    if (!filePreview.goToPage(entry.page)) return false
                    if (source) {
                        pageBack = remember(pageBack, source)
                        pageForward = []
                    }
                    previewDialog.pageDestination = positioned ? {position, revision: filePreview.viewRevision} : null
                    Qt.callLater(revealPageDestination)
                    return true
                }
                function moveHistory(back) {
                    const history = back ? pageBack : pageForward
                    if (!historyReady || !history.length) return
                    const target = history[history.length - 1]
                    const source = currentReadingPosition()
                    if (!filePreview.goToPage(target.page)) return
                    if (back) {
                        pageBack = history.slice(0, -1)
                        pageForward = remember(pageForward, source)
                    } else {
                        pageForward = history.slice(0, -1)
                        pageBack = remember(pageBack, source)
                    }
                    previewDialog.pageDestination = {center: target.center, revision: filePreview.viewRevision}
                    if (previewDialog.outlineOpen)
                        previewDialog.closeOutline()
                    else if (previewDialog.toolsOpen)
                        previewDialog.setTools(false)
                    else {
                        previewPane.forceActiveFocus(Qt.OtherFocusReason)
                        previewDialog.focusContent()
                    }
                    Qt.callLater(revealPageDestination)
                }
                function revealPageDestination() {
                    const destination = previewDialog.pageDestination
                    if (!destination) return
                    if (destination.revision !== filePreview.viewRevision || filePreview.status === "error") {
                        previewDialog.pageDestination = null
                        return
                    }
                    if (filePreview.status !== "ready" || previewImage.status !== Image.Ready) return
                    reframe()
                    if (!viewMetrics || viewMetrics.revision !== destination.revision) return
                    previewDialog.pageDestination = null
                    if (destination.center) {
                        const center = pagePoint(destination.center.x, destination.center.y)
                        cancelFlick()
                        positionWithinBounds(center.x - width / 2, center.y - height / 2)
                        return
                    }
                    const position = filePreview.destinationPosition(destination.position)
                    const hasX = position.x !== undefined
                    const hasY = position.y !== undefined
                    const point = pagePoint(hasX ? position.x : 0.5, hasY ? position.y : 0.5)
                    const opposite = position.oppositeX === undefined ? point : pagePoint(position.oppositeX, position.oppositeY)
                    const x = viewMetrics.sideways ? hasY : hasX
                    const y = viewMetrics.sideways ? hasX : hasY
                    cancelFlick()
                    positionWithinBounds(x ? Math.min(point.x, opposite.x) : contentX - originX,
                                         y ? Math.min(point.y, opposite.y) : contentY - originY)
                }
                function revealMatch() {
                    const match = previewDialog.match
                    const revision = previewDialog.findView.revision
                    if (!match || revealedMatch === revision || filePreview.status !== "ready"
                            || previewImage.status !== Image.Ready)
                        return
                    reframe()
                    if (!viewMetrics || viewMetrics.revision !== filePreview.viewRevision)
                        return
                    const box = match.boxes[0]
                    const target = pagePoint(box.x + box.width / 2, box.y + box.height / 2)
                    cancelFlick()
                    positionWithinBounds(target.x - width / 2, target.y - height / 2)
                    revealedMatch = revision
                }
                function reframe(anchor) {
                    if (!visible || previewViewport.width <= 0 || previewViewport.height <= 0)
                        return
                    const old = viewMetrics
                    const revision = filePreview.viewRevision
                    const sameView = old && old.revision === revision
                    // Keep usable geometry while the renderer is replacing the image.
                    let sourceAspect
                    if (previewImage.status === Image.Ready && filePreview.status === "ready")
                        sourceAspect = previewImage.sourceSize.width / previewImage.sourceSize.height
                    else if (sameView)
                        sourceAspect = old.sourceAspect
                    else
                        return
                    const w = previewViewport.width
                    const h = previewViewport.height
                    const zoom = previewDialog.zoom
                    const fitWidth = previewDialog.fitPdfWidth
                    const turn = previewDialog.pdfRotation
                    const sideways = turn % 2 === 1
                    const aspect = sideways ? 1 / sourceAspect : sourceAspect
                    if (sameView && old.width === w && old.height === h && old.sourceAspect === sourceAspect
                            && old.zoom === zoom && old.fitWidth === fitWidth && old.turn === turn)
                        return
                    const x = anchor ? anchor.x : w / 2
                    const y = anchor ? anchor.y : h / 2
                    let imageX = 0.5
                    let imageY = previewDialog.paged ? 0 : 0.5
                    if (sameView) {
                        const oldLeft = (old.contentWidth - old.imageWidth) / 2
                        const oldTop = (old.contentHeight - old.imageHeight) / 2
                        imageX = (contentX - originX + (anchor ? x : old.width / 2) - oldLeft) / old.imageWidth
                        imageY = (contentY - originY + (anchor ? y : old.height / 2) - oldTop) / old.imageHeight
                        if (anchor) {
                            imageX = Math.max(0, Math.min(1, imageX))
                            imageY = Math.max(0, Math.min(1, imageY))
                        }
                        // Rotate the normalized reading point along with the rendered page.
                        const fromX = imageX
                        switch ((turn - old.turn + 4) % 4) {
                        case 1: imageX = 1 - imageY; imageY = fromX; break
                        case 2: imageX = 1 - imageX; imageY = 1 - imageY; break
                        case 3: imageX = imageY; imageY = 1 - fromX; break
                        }
                    }
                    const imageWidth = (fitWidth ? w : Math.min(w, h * aspect)) * zoom
                    const imageHeight = imageWidth / aspect
                    const nextWidth = Math.max(w, imageWidth)
                    const nextHeight = Math.max(h, imageHeight)
                    cancelFlick()
                    viewMetrics = {width: w, height: h, contentWidth: nextWidth, contentHeight: nextHeight,
                                   imageWidth, imageHeight, sourceAspect, turn, sideways, zoom, fitWidth, revision}
                    positionWithinBounds(imageX * imageWidth + (nextWidth - imageWidth) / 2 - x,
                                         imageY * imageHeight + (nextHeight - imageHeight) / 2 - y)
                }
                WheelHandler {
                    id: previewWheelZoom
                    parent: previewImageScroll
                    target: null
                    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                    acceptedModifiers: Qt.ControlModifier
                    enabled: previewImageScroll.enabled && previewDialog.opened && filePreview.canZoom
                    onWheel: event => {
                        const delta = event.angleDelta.y || event.pixelDelta.y
                        if (!delta) {
                            event.accepted = false
                            return
                        }
                        // A Flickable can deliver the handler's position in scrolled content coordinates.
                        const anchor = previewImageScroll.mapFromItem(null, previewWheelZoom.point.scenePosition)
                        previewDialog.changeZoom(previewDialog.zoom * Math.pow(1.5, delta / 120), anchor)
                    }
                }
                MouseArea {
                    id: previewPointerPan
                    property bool panning: false
                    property bool dragged: false
                    property point lastPosition
                    property point pressPosition
                    property var pressedLink: null
                    property bool pointingAtLink: containsMouse && linkAt(mouseX, mouseY) !== null
                    parent: previewImageScroll
                    anchors.fill: parent
                    enabled: previewImageScroll.pointerPannable || pdfPageLinks.count > 0
                    acceptedButtons: Qt.LeftButton
                    preventStealing: true
                    hoverEnabled: true
                    cursorShape: dragged && panning ? Qt.ClosedHandCursor
                        : pointingAtLink ? Qt.PointingHandCursor
                        : previewImageScroll.pointerPannable ? Qt.OpenHandCursor : Qt.ArrowCursor
                    function linkAt(x, y) {
                        for (let index = pdfPageLinks.count - 1; index >= 0; --index) {
                            const link = pdfPageLinks.itemAt(index)
                            if (link && link.contains(mapToItem(link, x, y))) return link
                        }
                        return null
                    }
                    function resetPointer() {
                        pressedLink = null
                        panning = false
                        dragged = false
                    }
                    onPressed: mouse => {
                        const link = linkAt(mouse.x, mouse.y)
                        const canPan = previewImageScroll.pointerPannable && mouse.source === Qt.MouseEventNotSynthesized
                        if (mouse.modifiers !== Qt.NoModifier || (!link && !canPan)) {
                            mouse.accepted = false
                            return
                        }
                        pressedLink = link
                        pressPosition = lastPosition = Qt.point(mouse.x, mouse.y)
                        panning = canPan
                        previewImageScroll.cancelFlick()
                        previewImage.forceActiveFocus(Qt.MouseFocusReason)
                    }
                    onPositionChanged: mouse => {
                        if ((pressedLink || panning) && !dragged
                                && Math.hypot(mouse.x - pressPosition.x, mouse.y - pressPosition.y)
                                   >= Qt.styleHints.startDragDistance)
                            dragged = true
                        if (!panning) return
                        previewImageScroll.pan(lastPosition.x - mouse.x, lastPosition.y - mouse.y)
                        lastPosition = Qt.point(mouse.x, mouse.y)
                    }
                    onReleased: mouse => {
                        const link = pressedLink
                        const activate = link && !dragged && link === linkAt(mouse.x, mouse.y)
                        resetPointer()
                        if (activate) link.activate()
                    }
                    onCanceled: resetPointer()
                    onEnabledChanged: if (!enabled) resetPointer()
                }
                Image {
                    id: previewImage
                    readonly property var metrics: previewImageScroll.viewMetrics
                    x: (previewImageScroll.contentWidth - width) / 2
                    y: (previewImageScroll.contentHeight - height) / 2
                    width: metrics ? (metrics.sideways ? metrics.imageHeight : metrics.imageWidth) : 0
                    height: metrics ? (metrics.sideways ? metrics.imageWidth : metrics.imageHeight) : 0
                    rotation: metrics ? metrics.turn * 90 : 0
                    source: filePreview.imageUrl
                    onSourceChanged: Qt.callLater(previewImageScroll.reframe)
                    onStatusChanged: {
                        Qt.callLater(previewImageScroll.reframe)
                        Qt.callLater(previewImageScroll.revealMatch)
                        Qt.callLater(previewImageScroll.revealPageDestination)
                    }
                    onSourceSizeChanged: Qt.callLater(previewImageScroll.reframe)
                    cache: false
                    fillMode: Image.PreserveAspectFit
                    smooth: true
                    activeFocusOnTab: true
                    Accessible.role: Accessible.Graphic
                    Accessible.focusable: true
                    Accessible.name: previewDialog.paged
                        ? filePreview.name + qsTr(", page %1 of %2").arg(filePreview.page).arg(filePreview.pages)
                        : filePreview.name
                    Repeater {
                        model: previewDialog.match && previewImage.status === Image.Ready
                            && filePreview.status === "ready" ? previewDialog.match.boxes : []
                        Rectangle {
                            required property var modelData
                            x: (previewImage.width - previewImage.paintedWidth) / 2 + modelData.x * previewImage.paintedWidth
                            y: (previewImage.height - previewImage.paintedHeight) / 2 + modelData.y * previewImage.paintedHeight
                            width: modelData.width * previewImage.paintedWidth
                            height: modelData.height * previewImage.paintedHeight
                            color: "#ffd34e"
                            opacity: 0.46
                            Accessible.ignored: true
                        }
                    }
                    Repeater {
                        id: pdfPageLinks
                        model: previewImageScroll.enabled && previewImage.status === Image.Ready
                            && filePreview.status === "ready" ? filePreview.pageLinks : []
                        Rectangle {
                            id: pdfPageLink
                            required property var modelData
                            x: (previewImage.width - previewImage.paintedWidth) / 2 + modelData.x * previewImage.paintedWidth
                            y: (previewImage.height - previewImage.paintedHeight) / 2 + modelData.y * previewImage.paintedHeight
                            width: modelData.width * previewImage.paintedWidth
                            height: modelData.height * previewImage.paintedHeight
                            color: "transparent"
                            border.width: activeFocus ? 2 : 0
                            border.color: theme.tokens.colors.focus
                            activeFocusOnTab: true
                            Accessible.role: Accessible.Link
                            Accessible.name: qsTr("Go to PDF page %1").arg(modelData.page)
                            Accessible.focusable: true
                            Accessible.onPressAction: activate()
                            function activate() {
                                previewImage.forceActiveFocus(Qt.OtherFocusReason)
                                previewImageScroll.followDestination(modelData)
                            }
                            onActiveFocusChanged: {
                                if (!activeFocus) return
                                const center = mapToItem(previewImageScroll, width / 2, height / 2)
                                if (center.x < 0 || center.x > previewImageScroll.width
                                        || center.y < 0 || center.y > previewImageScroll.height) {
                                    previewImageScroll.pan(center.x - previewImageScroll.width / 2,
                                                           center.y - previewImageScroll.height / 2)
                                }
                            }
                            Keys.onReturnPressed: event => { if (!event.isAutoRepeat) activate() }
                            Keys.onEnterPressed: event => { if (!event.isAutoRepeat) activate() }
                            Keys.onSpacePressed: event => { if (!event.isAutoRepeat) activate() }
                        }
                    }
                    Keys.onPressed: event => {
                        if (event.modifiers !== Qt.NoModifier && event.modifiers !== Qt.KeypadModifier)
                            return
                        switch (event.key) {
                        case Qt.Key_Left:
                        case Qt.Key_Right:
                            if (filePreview.status === "ready" && !previewImageScroll.pointerPannable
                                    && previewDialog.navigateFile(event))
                                return
                            previewImageScroll.pan(event.key === Qt.Key_Left ? -40 : 40, 0)
                            break
                        case Qt.Key_Up: previewImageScroll.pan(0, -40); break
                        case Qt.Key_Down: previewImageScroll.pan(0, 40); break
                        default: return
                        }
                        event.accepted = true
                    }
                }
                ScrollBar.vertical: ScrollBar {}
                ScrollBar.horizontal: ScrollBar {}
            }
            ScrollView {
                id: previewTextScroll
                anchors.fill: parent
                visible: filePreview.kind === "text" || previewDialog.showPdfPageText
                enabled: !previewDialog.toolsOpen
                clip: true
                onHeightChanged: if (previewDialog.findReplacesHeading) Qt.callLater(revealMatch)
                contentWidth: previewDialog.showPdfPageText || previewWrap.checked ? availableWidth
                    : Math.max(availableWidth, previewText.contentWidth + previewText.leftPadding + previewText.rightPadding)
                ScrollBar.horizontal: ScrollBar {
                    policy: previewDialog.showPdfPageText || previewWrap.checked ? ScrollBar.AlwaysOff : ScrollBar.AsNeeded
                }
                property int highlightedStart: -1
                property int highlightedEnd: -1

                function revealMatch() {
                    if (highlightedStart >= 0 && previewText.selectionStart === highlightedStart
                            && previewText.selectionEnd === highlightedEnd)
                        previewText.deselect()
                    highlightedStart = -1
                    highlightedEnd = -1
                    const match = previewDialog.findView.match
                    if (!visible || !previewDialog.findOpen || !previewDialog.textFind
                            || match.start === undefined || match.end > previewText.length)
                        return
                    previewText.select(match.start, match.end)
                    highlightedStart = match.start
                    highlightedEnd = match.end
                    const scroll = contentItem
                    const rect = previewText.positionToRectangle(match.start)
                    const x = previewText.x + rect.x
                    const y = previewText.y + rect.y
                    if (!previewWrap.checked && (x < scroll.contentX || x + rect.width > scroll.contentX + scroll.width)) {
                        const stop = scroll.originX + Math.max(0, scroll.contentWidth - scroll.width)
                        scroll.contentX = Math.max(scroll.originX, Math.min(stop, x - 12))
                    }
                    if (y < scroll.contentY || y + rect.height > scroll.contentY + scroll.height) {
                        const stop = scroll.originY + Math.max(0, scroll.contentHeight - scroll.height)
                        scroll.contentY = Math.max(scroll.originY, Math.min(stop, y - 12))
                    }
                }

                TextArea {
                    id: previewText
                    Keys.onPressed: event => {
                        if (!selectedText.length && filePreview.multipleFiles)
                            previewDialog.navigateFile(event)
                    }
                    text: previewDialog.pdfPageTextOpen ? previewDialog.pdfPageTextView.text : filePreview.text
                    placeholderText: previewDialog.showPdfPageText
                        ? (previewDialog.pdfPageTextView.recognizing ? qsTr("Recognizing page text…")
                            : previewDialog.pdfPageTextView.busy || filePreview.busy ? qsTr("Reading page text…")
                            : previewDialog.pageTextMessage) : ""
                    textFormat: TextEdit.PlainText
                    readOnly: true
                    selectByMouse: true
                    persistentSelection: previewDialog.findOpen || previewDialog.pdfPageTextOpen
                    wrapMode: previewDialog.showPdfPageText || previewWrap.checked ? TextEdit.Wrap : TextEdit.NoWrap
                    font: theme.editorFont
                    color: theme.tokens.colors.text
                    Accessible.name: previewDialog.showPdfPageText ? qsTr("PDF page text") : qsTr("File preview text")
                    Accessible.description: previewDialog.showPdfPageText
                        ? filePreview.name + qsTr(", page %1. ").arg(filePreview.page)
                            + (previewDialog.pdfPageTextView.recognized ? qsTr("Recognized text. ") : "") + placeholderText
                        : filePreview.name
                    Binding { target: previewText; property: "topPadding"; value: 0; when: previewDialog.findReplacesHeading }
                    Binding { target: previewText; property: "bottomPadding"; value: 0; when: previewDialog.findReplacesHeading }
                }
            }
            Luma.ActivityIndicator {
                anchors.centerIn: parent
                width: Math.min(implicitWidth, parent.width)
                height: Math.min(implicitHeight, parent.height)
                busy: filePreview.busy
                reduceMotion: theme.reduceMotion
            }
            Rectangle {
                anchors.fill: parent
                visible: previewImage.activeFocus && previewDialog.hostWindow.active
                color: "transparent"
                border.width: 2
                border.color: theme.tokens.colors.focus
            }
            Rectangle {
                anchors.fill: parent
                visible: previewDialog.outlineOpen
                color: theme.tokens.colors.surface
                ListView {
                    id: pdfOutline
                    anchors.fill: parent
                    clip: true
                    activeFocusOnTab: true
                    keyNavigationEnabled: true
                    model: previewDialog.outlineView.entries
                    Accessible.role: Accessible.List
                    Accessible.name: qsTr("PDF contents")
                    Accessible.description: outlineNotice.text
                    highlightMoveDuration: 0
                    onCountChanged: focusCurrentPage()
                    ScrollBar.vertical: ScrollBar {}
                    footer: Label {
                        width: pdfOutline.width
                        height: visible ? 24 : 0
                        visible: pdfOutline.count > 0 && previewDialog.outlineView.limited
                        leftPadding: 8
                        text: qsTr("Showing the first available bookmarks.")
                        elide: Text.ElideRight
                    }
                    function focusCurrentPage() {
                        if (!count) return
                        const entry = model.findIndex(bookmark => bookmark.page === filePreview.page)
                        currentIndex = Math.max(0, entry)
                        positionViewAtIndex(currentIndex, ListView.Contain)
                    }
                    function activate(index) {
                        if (index < 0 || index >= count || !previewImageScroll.followDestination(model[index])) return
                        previewDialog.closeOutline()
                    }
                    Keys.onPressed: event => {
                        if ((event.modifiers & ~Qt.KeypadModifier) !== Qt.NoModifier) return
                        const step = Math.max(1, Math.floor(height / 24) - 1)
                        switch (event.key) {
                        case Qt.Key_Space:
                        case Qt.Key_Return:
                        case Qt.Key_Enter:
                            if (!event.isAutoRepeat) activate(currentIndex)
                            break
                        case Qt.Key_Home: currentIndex = count ? 0 : -1; break
                        case Qt.Key_End: currentIndex = count - 1; break
                        case Qt.Key_PageUp: currentIndex = count ? Math.max(0, currentIndex - step) : -1; break
                        case Qt.Key_PageDown: currentIndex = Math.min(count - 1, currentIndex + step); break
                        default: return
                        }
                        event.accepted = true
                    }
                    delegate: ItemDelegate {
                        required property var modelData
                        required property int index
                        width: ListView.view.width
                        height: 24
                        leftPadding: 8 + 12 * Math.min(6, modelData.level)
                        rightPadding: 16
                        highlighted: ListView.isCurrentItem
                        activeFocusOnTab: false
                        Accessible.role: Accessible.ListItem
                        Accessible.name: modelData.title + qsTr(", page %1").arg(modelData.page)
                        Accessible.selectable: true
                        Accessible.selected: highlighted
                        Accessible.onPressAction: pdfOutline.activate(index)
                        onClicked: pdfOutline.activate(index)
                        contentItem: RowLayout {
                            Label {
                                Layout.fillWidth: true
                                text: modelData.title
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                Accessible.ignored: true
                            }
                            Label {
                                text: String(modelData.page)
                                color: theme.tokens.colors.muted
                                Accessible.ignored: true
                            }
                        }
                    }
                }
                Label {
                    id: outlineNotice
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    leftPadding: 8
                    visible: !pdfOutline.count
                    text: previewDialog.outlineView.busy ? qsTr("Loading contents…")
                        : previewDialog.statusMessage(previewDialog.outlineView.error) || (pdfOutline.count
                            ? (previewDialog.outlineView.limited ? qsTr("Showing the first available bookmarks.") : "")
                            : (previewDialog.outlineView.limited ? qsTr("No page bookmarks found within the limit.") : qsTr("No page bookmarks.")))
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                }
            }
            Label {
                anchors.fill: parent
                visible: previewDialog.shortPanel && !previewDialog.toolsOpen && !filePreview.busy
                         && !filePreview.passwordRequired && filePreview.status !== "ready"
                text: previewDialog.previewMessage
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                elide: Text.ElideRight
                color: theme.tokens.colors.muted
                verticalAlignment: Text.AlignVCenter
            }
            Rectangle {
                anchors.fill: parent
                visible: shortToolsScroll.visible
                color: theme.tokens.colors.surface
            }
            TaskDialogScroll {
                hostWindow: previewDialog.hostWindow
                id: shortToolsScroll
                anchors.fill: parent
                visible: previewDialog.shortPanel && previewDialog.toolsOpen
                body: GridLayout {
                    id: shortToolsBody
                    parent: shortToolsScroll.contentItem
                    width: shortToolsScroll.width
                    height: implicitHeight
                    columns: 1
                    rowSpacing: 4
                }
            }
        }
    }
}
